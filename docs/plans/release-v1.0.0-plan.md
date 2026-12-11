# Release v1.0.0 — Plan

**Status:** DRAFT (criteria refreshed 2026-12-09 at v0.9.0)
**Created:** 2026-04-04
**Last refreshed:** 2026-12-09
**Target version:** `1.0.0`
**Context:** Follows `docs/plans/pre-release-v0.2.0-plan.md`. Current release is `0.9.0` (`pyproject.toml`). v1.0.0 is a stability and feature-completeness declaration — the point at which the public API is stable, the core workflows are reliable and tested, and a new user on any platform can install and use the tool without manual configuration.

<!-- COMP-128 / D5 (c): list EVERY `## ` and EVERY `### ` heading in the real doc,
  with GitHub-style anchors (lowercase, spaces→hyphens, punctuation stripped) so
  they navigate in-window (incl. VS Code Remote-SSH). `companion toc check` validates this
  once COMP-127 lands. If all-`###` proves too noisy, fall back to D5 (a) "meaningful
  `###`" — a deterministic OR-rule: include a `###` when it (1) has child `####`,
  (2) its section body ≥ ~8-10 lines, (3) its parent `##` is allowlisted (Decisions /
  Open Questions / appendices), or (4) matches a pattern (`### Decision N`, `### D\d+`);
  `<!-- toc:skip -->` / `<!-- toc:include -->` on a heading override the heuristic. -->

## Table of Contents

- [Overview](#overview)
- [v1.0.0 Readiness Criteria](#v100-readiness-criteria)
- [Version Milestone Map](#version-milestone-map)
- [Milestone Breakdown](#milestone-breakdown)
- [Honest Advisories](#honest-advisories)
- [Out of Scope for v1.0.0](#out-of-scope-for-v100)
- [Open Questions](#open-questions)
- [Approval Log](#approval-log)

## Overview

v1.0.0 is not a feature dump — it's a quality gate. The package should be cross-platform, have all core workflows tested and reliable, have no personal or proprietary references in the codebase, and be something a developer unfamiliar with your setup could clone and get running from the README alone. The gap from 0.2.0 to 1.0.0 is roughly 4–5 focused milestones, each shipping independently.

> **Feedback Round 1:**
> - <enter feedback here>

## v1.0.0 Readiness Criteria

All open criteria below must be met before tagging v1.0.0. Refreshed 2026-12-09 against `0.9.0`; the release-tracking issue depends on every open criterion's issue so it becomes ready only once all blockers are closed.

| # | Criterion | Status (2026-12-09) | Evidence / Tracking |
|---|---|---|---|
| C1 | Test coverage ≥95%, no lazily-added `# pragma: no cover` | Met | Coverage gap resolved in `main.py`; only 3 justified `# pragma: no cover` lines exist across `src/` (POSIX-only import guard, optional Pillow import, `__main__` entry guard), enforced by pre-commit and review gates. |
| C2 | Session-lifecycle & multi-client reliability (replaces retired handoff queue removed in v0.8.0) | Met | Handoff queue retired in v0.8.0; replaced by cross-client adoption (`claude`, `cx`, `agy`, `pi`), durable supervisor exit persistence, and the session-leak/reaper test suites enforced on Linux, macOS, and Windows CI. |
| C3 | Usage telemetry & alerting working end-to-end | Open | Phase 3 alerting gaps remain open (tracked by the Phase 3 alerting task). |
| C4 | Windows out-of-box: installs and runs without manual env var config | Open | Prior POSIX `SIGQUIT` launch blocker is resolved, but bare-mode Windows TUI/keyboard handling, automated Windows tmux/zsh provisioning, and full OS-agnostic CLI work remain open. |
| C5 | Privacy clean: zero proprietary/personal identifiers in `src/`, `tests/`, and `docs/` | Open | `src/` and `tests/` are gated at 0 violations by `tests/test_public_repo_hygiene.py` in CI; final `docs/` scrub and guard widening remain open. |
| C6 | CLI interface stable — no known planned breaking changes post-1.0 | Met (2026-12-11) | The CLI framework decision is made: the `ai` CLI stays on Click, with no Typer migration planned ([cli-framework.md](../designs/cli-framework.md)); single-source CLI docs (`scripts/generate_docs.py`) and `{verb}-{noun}` / short+long flag conventions are enforced. |
| C7 | First-run UX: new user can install and use core commands from README alone | Open | Tracked by the CLI ergonomics and first-run UX audit task. |
| C8 | Demo GIF in README | Open | Tracked by the README/portfolio demo recording task. |
| C9 | No known P0/P1 bugs | Open | Release-time gate: verify zero open P0/P1 bugs before cutting the v1.0.0 tag. |
| C10 | Security hardening complete | Met | Verified by CodeQL (`actions` + `python`), gitleaks, credential environment scrubbing in `tests/conftest.py`, atomic `replace_file` state writes, `tests/test_desktop_escape_guard.py`, and `tests/test_public_repo_hygiene.py`. |
| C11 | AI provider support is config-driven — adding a new provider requires no code changes | Deferred (post-1.0) | Deferred to post-v1.0.0; not a v1.0.0 release blocker. |

## Version Milestone Map

```text
0.2.0 – 0.9.0  Shipped (foundations, process hygiene, multi-client c/g/p/cx,
               session naming/adoption/migration, selective CI, Windows/macOS/Linux matrix;
               handoff queue retired in v0.8.0)
  ↓
0.9.x  Close remaining v1.0.0 readiness criteria:
         - C3: Phase 3 alerting gaps
         - C4: Windows bare-mode TUI/keyboard, automated tmux/zsh provisioning, OS-agnostic CLI
         - C5: Final docs/ hygiene scrub and guard widening
         - C7 & C8: First-run UX audit and updated README demo
         - C9: Zero open P0/P1 bugs
  ↓
1.0.0  Stability declaration — all open criteria met, tagged via release workflow
```

## Milestone Breakdown

### v0.2.0 — Foundations
**Plan:** `docs/plans/pre-release-v0.2.0-plan.md`

Test quality recovery (T-00–T-07), process hygiene (`ai ps`), privacy audit (scrub all personal/proprietary references, rename `_is_managed_platform()`), CLAUDE.md/GEMINI.md alignment lint script, git history squash, PyPI publish.

**Criteria unlocked:** C1 (partial), C5, C10 (already done)

---

### v0.3.0 — Handoff Queue Reliability
**Tasks:** handoff reliability testing (handoff pickup task folded in)

End-to-end testing and hardening of the 5-layer handoff pickup system. Unit and integration tests for same-machine and cross-machine scenarios. All pickup layers verified with layer attribution in `handoff-events.jsonl`. Fix any gaps found during testing.

This is the most operationally critical milestone — the handoff queue is foundational to how you work across sessions and machines. It should not be declared "working" without a proper test suite behind it.

**Criteria unlocked:** C2

---

### v0.4.0 — Usage Telemetry
**Tasks:** usage telemetry; native usage API investigation

Complete the quota telemetry loop: live UAT of `ai quota scrape`, Slack webhook alert, `ai quota status/history` reading from local SQLite. Investigate native CC usage API — if a stable local cache or IPC exists, replace tmux scraping before v1.0.0. See advisory below.

**Criteria unlocked:** C3

---

### v0.5.0 — Cross-Platform

Windows out-of-box support: OS-aware default paths, Windows-compatible subprocess calls, no hardcoded POSIX assumptions, CI matrix expanded to include Windows. `ai setup` should work on a fresh Windows machine with no manual env var config.

**Criteria unlocked:** C4

---

### v0.6.0 — Polish and UX
**Tasks:** demo GIF; logo polish; first-run UX audit

- Demo GIF: update `demo/demo.tape` to show current feature set, human runs `vhs` and embeds in README
- Logo polish: increase stroke weight so logo holds up at small sizes
- CLI ergonomics + first-run UX audit: walk through the tool as a new user on each platform, verify `ai setup` end-to-end from a fresh install, fix any gaps

**Criteria unlocked:** C7, C8

---

### v1.0.0 — Stability Declaration

All criteria C1–C10 verified. Explicit API stability commitment added to README ("v1.0.0+ CLI interface is stable — no breaking changes without a major version bump"). Final review pass on all public-facing docs.

---

## Honest Advisories

**1. Quota scraping is fragile — resolve before v1.0.0.**
The current implementation scrapes `/usage` output from a hidden tmux pane. This is inherently brittle: it depends on CC's output format, pane timing, and tmux availability. Before declaring v1.0.0, the investigation into a native CC usage API must be resolved. If a stable local cache or IPC exists, replace the scraper. If not, the tmux approach should at minimum have a timeout + retry strategy and clear failure modes documented. Shipping a fragile telemetry story as v1.0.0 is a credibility risk.

**2. Handoff queue needs a real test suite, not just manual validation.**
The current state is "it mostly works in happy-path testing." That's not v1.0.0 quality. Handoff reliability testing is the most important milestone between here and 1.0.0 — don't skip it or treat it as optional polish.

**3. First-run experience needs an audit before v1.0.0.**
`ai setup` is a good start but I'd want to verify end-to-end: fresh macOS, Linux, and Windows installs from `pip install ai-cli-utils` → `ai setup` → working. Any manual steps that survive that flow are regressions against C4/C6. Add this as part of the v0.6.0 docs/polish milestone.

**4. CLAUDE.md/GEMINI.md alignment belongs at v1.0.0, not post.**
This is a dev-workflow task, but it's also a signal of platform maturity. A project where the two agent config files drift silently is a maintenance liability. Put it at v1.0.0 as the final gate, not post.

**5. Release Drafter is post-1.0.**
It's only useful when there are regular external PRs. Not a v1.0.0 blocker.

---

## Out of Scope for v1.0.0

- Release Drafter — post-1.0, needs external contributor volume
- Web dashboard — not part of this package's scope

---

## Open Questions

1. **Native usage API resolution gate** — should confirming/ruling out a native CC usage API be a hard gate before shipping v0.4.0 telemetry? Or ship the tmux approach with documented limitations and revisit post-1.0?

> **Feedback Round 1:**
> - <enter feedback here>

## Approval Log

| Date | Round | Decision |
|------|-------|----------|
