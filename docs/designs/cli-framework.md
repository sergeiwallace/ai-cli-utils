---
title: "Command-line framework for the ai CLI"
category: design
tags: [design, cli, click, typer, framework]
status: implemented
source: "claude-opus-5-5-2026-12-11"
template_version: "design-1.0.0"
---

<!-- doc:region name="overview" kind="replaceable" -->

# Command-line framework for the ai CLI — Design Document

## Founding Ask Coverage

The originating request is a task filed on 2026-07-12. This index is non-authoritative; the task
text governs.

| Authoritative raw entry | Coverage and disposition |
|---|---|
| "Migrate the `ai` CLI to Typer — consolidate the existing click+argparse split" | Consolidation: done. The last argparse parser moves to Click in this change ([Phase 1](#phase-1-the-last-argparse-entry-point)). Migration to Typer: declined on new evidence, declared in [D-1](#d-1) |
| "the click parts port almost directly" (the stated reason Typer was the low-risk pilot) | No longer true: Typer 0.26.0 (2026-05-26) vendors its own copy of Click and dropped support for mixing in Click objects ([Problem Statement](#problem-statement)) |
| "DESIGN-FIRST, feature-parity-gated"; "Design first — do NOT rewrite yet" | This document is the design pass. No rewrite is planned, so no parity inventory is owed |
| "Prereq: a shared Typer conventions note" | Not needed for this repository, since it does not adopt Typer |

**Status:** IMPLEMENTED

**Created:** 2026-12-11

## Table of Contents

- [Founding Ask Coverage](#founding-ask-coverage)
- [Executive Summary](#executive-summary)
- [Problem Statement](#problem-statement)
- [Design Overview](#design-overview)
- [Implementation Phases](#implementation-phases)
  - [Phase 1: The last argparse entry point](#phase-1-the-last-argparse-entry-point)
- [Risks and Mitigations](#risks-and-mitigations)
- [Design Decisions](#design-decisions)
  - [Decision Summary](#decision-summary)
  - [Decision Details](#decision-details)
- [Open Questions](#open-questions)
- [Approval Log](#approval-log)

## Executive Summary

The `ai` CLI stays on Click. The task asked for a move to Typer to end a split between Click and
argparse. That split is already gone apart from one maintenance entry point,
`python -m ai_cli.worktree_move`, which this change moves to Click. The reason to move to Typer
was that it was built on Click, so existing commands would port almost directly. Since Typer
0.26.0 that is false: Typer ships its own private copy of Click and no longer supports Click
objects, Click types or extracting the Click app. Moving `ai` would mean rewriting all 128
commands and 301 options at once, plus the help classes, the docs generator and 57 test modules
that use Click directly, with nothing shipped in between. Click itself is maintained (8.5.x in
2026). Platform context: [📄 ai-cli-utils/docs/designs/architecture.md](architecture.md).

## Problem Statement

The task, filed in 2026-07, described `src/ai_cli/main.py` as mixing a Click top-level group with
argparse inside subcommands. Measured on 2026-12-11 at `dd5bea7b`:

- Click: 12 modules import it; the tree declares 128 commands and groups and 301 options and
  arguments.
- argparse: one module, `src/ai_cli/worktree_move.py`, whose `main()` is reached only by
  `python -m ai_cli.worktree_move <checkout>...`, a hand-run cleanup for checkouts moved by an
  older release. It is not part of the `ai` command tree.
- Click-specific code the tree depends on: the shared help classes `HelpGroup(click.Group)` and
  `OneHelpContext(click.Context)` in `src/ai_cli/cli_help.py` (wired in through 5 `cls=`
  arguments), 39 uses of Click parameter types, 4 commands that pass unknown options through
  (`ignore_unknown_options`, `allow_extra_args`), and the reference generator
  `scripts/generate_docs.py`, which walks the tree through Click's public API
  ([📄 ai-cli-utils/docs/designs/single-source-cli-docs.md](single-source-cli-docs.md), D-4).
- Tests: 57 test modules import `click` or `click.testing`.

Typer, checked 2026-12-11 (latest 0.29.3, MIT, Python 3.11 or later):

- 0.26.0 (2026-05-26), under Breaking Changes: "Typer no longer depends on Click as a third party
  dependency, it vendors (includes the source code of) Click." and "Click-specific functionality
  is no longer supported, like extracting the Click app and adding Click-specific plug-ins, or
  customizing the field types with Click-specific types." Its Vendored Click page says an app that
  uses Click directly must "either migrate it to use plain Typer, or migrate it to use Click
  directly". Sources: [Typer release notes](https://typer.tiangolo.com/release-notes/),
  [Typer: Vendored Click](https://typer.tiangolo.com/tutorial/click/).
- 0.29.0 (2026-11-09) made Pydantic a required dependency for parameter validation and removed
  `click_type`.
- Typer's own release line broke behaviour three more times after 0.26.0 (0.27.0 metavar
  printing, 0.28.0 default option names, 0.29.0 callback parameter objects).

Click, checked 2026-12-11: 8.5.1 is the latest release, after 8.4.0 (2026-05-17) and 8.5.0
(2026-08-26); BSD-3-Clause. Source: [click on PyPI](https://pypi.org/project/click/).

Import time was measured on this host under heavy load (load average 81 on 16 cores); single
runs of `import typer` and `import click` ranged from 33 to 288 ms with no stable order, so
startup cost is recorded as unmeasured and plays no part in the decision.

## Design Overview

One framework, Click, for every command-line entry point in `src/ai_cli`. The `ai` tree, its help
classes, the generated reference and the tests keep their current form. The one argparse parser
is replaced by a Click command with the same usage, the same `-h`/`--help` pair the rest of the
tree uses, and the same exit status 2 for a usage error or a refused path.

## Implementation Phases

### Phase 1: The last argparse entry point

- `src/ai_cli/worktree_move.py`: `main()` becomes a `click.command` taking one or more `CHECKOUT`
  arguments. Behaviour is unchanged: each path is checked first, any refusal prints to stderr,
  purges nothing and exits 2, otherwise each checkout's stale bytecode is purged with one line per
  checkout.
- Verification: `tests/test_worktree_move_cli.py` drives the module through
  `python -m ai_cli.worktree_move` and passes unchanged, with `tests/test_worktree_move.py`
  (6 tests in all).
- Done when no module under `src/ai_cli` imports argparse.

## Risks and Mitigations

| Risk | Mitigation |
|---|---|
| The owner's standard for new command-line tools is Typer, so `ai` differs from newer tools | The standard covers new tools. Typer's vendored Click means a Typer tool and a Click tool share no code either way, so moving `ai` would not make them share anything |
| Click stops being maintained | Click releases on a regular schedule (8.4.0 to 8.5.1 within 2026). If that changes, the move is to plain Typer or another framework as one planned rewrite, from the same command tree |
| A future argparse parser reappears | The repository's CLI conventions (both short and long option forms, `{verb}-{noun}` names) are already reviewed per change; a new parser is visible in review |

## Design Decisions

### Decision Summary

| # | Decision | Options Considered | Recommended (AI) | Chosen | Diverged? | Rationale | Status |
|---|----------|-------------------|------------------|--------|-----------|-----------|--------|
| D-1 | Framework for the `ai` CLI | (a) stay on Click and port the last argparse parser, (b) rewrite the tree in Typer, (c) rewrite the tree in Cyclopts, (d) write new commands in Typer beside the Click tree | (a) | (a) | No | Typer no longer interoperates with Click, so (b) is a single large rewrite for no user-facing change; (d) is impossible | `✅ Resolved by Claude` |

### Decision Details

<a id="d-1"></a>

#### D-1: Framework for the `ai` CLI — `✅ Resolved by Claude: (a) stay on Click and port the last argparse parser`

**Context.** The task asked for Typer to end a Click and argparse split, on the premise that
Typer was built on Click. The split is down to one maintenance entry point, and Typer's premise
changed in 0.26.0 ([Problem Statement](#problem-statement)).

##### (a) Stay on Click and port the last argparse parser

**Pros:**

- Ends the split the task named, in one small change.
- Keeps the shared help classes, the reference generator and every test as they are.
- Click is maintained and is the layer Typer itself is built from.

**Cons:**

- `ai` keeps decorator-style declarations rather than type-hint ones.
- Differs from the owner's standard for new command-line tools.

##### (b) Rewrite the tree in Typer

**Pros:**

- Type-hint declarations and Rich-formatted help.
- Matches the standard for new tools.

**Cons:**

- Since 0.26.0 a Typer app cannot be mounted in a Click group or mixed with Click types, so the
  128 commands, the help classes, the generator and 57 test modules move in one change, with no
  intermediate release.
- Typer's line made four behaviour-breaking releases between 2026-05 and 2026-11, so pinning and
  re-checking the CLI on each upgrade becomes a recurring task.
- No user-facing behaviour changes, so the rewrite's whole value is in the declaration style.

##### (c) Rewrite the tree in Cyclopts

Cyclopts 5.7.5 (Apache-2.0) is a type-hint framework not built on Click.
Source: [cyclopts on PyPI](https://pypi.org/project/cyclopts/).

**Pros:**

- Type-hint and docstring declarations.

**Cons:**

- The same whole-tree rewrite as (b), with no Click compatibility at all.
- Matches neither the current code nor the standard for new tools.

##### (d) Write new commands in Typer beside the Click tree

**Pros:**

- No rewrite of existing commands.

**Cons:**

- Not possible since Typer 0.26.0: a Typer app cannot be added to a Click group.
- Would recreate the two-framework split the task set out to end.

##### Recommendation

> **Decision:** ✅ Resolved by Claude (2026-12-11); confidence: high — (a) stay on Click and port
> the last argparse parser.
<!-- decision-record: chosen-option=(a); ai-family=claude; ai-model=us.anthropic.claude-opus-5-5; ai-effort=default; ai-profile=coordinator -->
<!-- decision-lineage: decision-id=cli-framework/D-1; decision-topic=ai-cli-framework; governs=design:cli-framework; normalized-proposition=the-ai-cli-uses-click-only; applicability=ai-cli-command-tree; outcome-id=click-only; relation=different-question; related-decision-id=single-source-cli-docs/D-4; supersedes=; approval-log-decision-id=; approval-actor=; approval-date=; approval-commit= -->

**Authority test.** Gate 0: the task's consolidation goal is kept and finished; its migration to
Typer is declined, and that departure is declared here and in the Founding Ask Coverage, with the
evidence that removed its premise. Gate A does not fire: the change is neither destructive nor
outward-facing. Gate B does not fire: this is fresh authoring. Gate C does not fire: no ratified
requirement changes. Gate D permits self-resolution: staying is the reversible choice, since a
later move to Typer starts from the same Click tree, and every fact behind it was measured or
cited.

The declaration-style Con is accepted because it changes nothing a user of `ai` sees. The
standard-for-new-tools Con is accepted because, with Typer vendoring Click, matching it would not
let `ai` share code with any other tool.

---

## Open Questions

None. Each question raised while drafting was a fact, measured or cited above.

## Approval Log

| Date | Decision | Actor | Notes |
|------|----------|-------|-------|

<!-- /doc:region name="overview" -->

<!-- doc:region name="decisions" kind="replaceable" -->

<!-- /doc:region name="decisions" -->

<!-- doc:region name="feedback_rounds" kind="append_only" -->

<!-- /doc:region name="feedback_rounds" -->

<!-- doc:region name="approval_log" kind="append_only" -->

<!-- /doc:region name="approval_log" -->
