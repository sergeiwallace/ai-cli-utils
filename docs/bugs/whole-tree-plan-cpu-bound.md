---
title: "The whole-tree test-selection plan reached its CPU bound on the CI runner"
category: bugs
tags: [ci, test-selection, performance, garbage-collection]
status: fixed
severity: P1
template_version: "bug-1.0.0"
related_docs:
  - docs/procedures/github-actions-status.md
---

# The whole-tree test-selection plan reached its CPU bound on the CI runner

## Symptoms

A merge-queue run failed
`tests/test_select_tests_repo_inventory.py::test_given_the_whole_tree_when_planned_then_it_finishes_within_the_time_bound`
on the Linux runner for a change that did not touch the planner:

```text
planning all 1240 tracked paths took 10.41 s of CPU time, over the 10.00 s bound
```

The bound reads CPU time, not wall time, so this was not runner noise. Every new
tracked file adds planning work, so the next queue batch would fail on an
unrelated change sooner or later.

## Root cause

The planner keeps every parsed syntax tree alive for the whole plan, and the
cyclic garbage collector kept rescanning those millions of nodes. A whole-tree
plan ran 768 collections, 5 of them full, and they took about a third of its CPU
time. After the matching cut below it still ran 472. The trees hold no reference
cycles, so the collections freed nothing.

The other large cost was matching: for every changed path that matched a
`[[scanners]]` or `[[map]]` row, the planner matched every test file against that
row's test globs again, about 1.6 million glob matches per whole-tree plan. A
separate change cut that cost, together with the per-path basename rebuilds and
several scan costs: it memoizes row test matches and indexes test files by stem.

## Fix

`build_plan` runs with the cyclic collector paused and restores the caller's
setting afterwards, also when the plan raises.

The plan output is byte-identical with and without the pause.

## Measurements

CPU seconds of `select_tests.main(["plan", "-a", ...])` over the same commit, with
the matching cut already in place, without and with the collector pause. The two
were interleaved on one shared Linux host under heavy load:

| Run | Without the pause | With the pause |
|-----|-------------------|----------------|
| 1 | 7.34 | 4.36 |
| 2 | 7.84 | 4.08 |
| 3 | 7.49 | 4.09 |

The plan measured 4.6 to 6.2 times the time it takes to parse every tracked
Python file once before the matching cut, 3.5 to 3.6 times after it, and 1.8 to
2.0 times with the collector also paused.

## Why the bound was not changed

The plan was not near its floor: repeated matching and collector overhead were
most of its CPU time. With both removed, the plan takes about 55 percent of the
CPU time it took with the matching cut alone, so the fixed 10 s runner bound
stays where its design put it. The first CI run after the change is the
measurement on the runner itself.

## Regression guard

`test_given_the_whole_tree_when_planned_then_the_cyclic_collector_never_runs_during_the_plan`
counts the collections that start while `build_plan` runs and requires none. Two
more tests require the collector to be enabled again after a plan that fails, and
to stay paused for a caller that paused it.
