---
title: "Session registration retry after a transient failure"
category: bug
tags: [bug]
status: complete
source: "tracked bug report"
template_version: "bug-1.0.0"
stub: false
---

# Session registration retry after a transient failure

## Founding Ask Coverage

No canonical founding-ask record was supplied for this focused repair.

<!-- doc:region name="summary" kind="replaceable" -->
## Summary

An interactive Antigravity session can remain absent from an external session registry after a transient failure during launch, even if later turns succeed.
<!-- /doc:region name="summary" -->

<!-- doc:region name="reproduction" kind="replaceable" -->
## Reproduction

Configure a registration command that fails on session confirmation, make the command succeed, then send a later PreInvocation event. The regression test exercises the real command as a subprocess.
<!-- /doc:region name="reproduction" -->

<!-- doc:region name="root_cause" kind="replaceable" -->
## Root Cause

Registration errors do not prevent session startup, and later PreInvocation events return before invoking registration. A failed initial attempt is consequently not retried. This establishes a recovery defect; it does not establish why any particular live session is missing.
<!-- /doc:region name="root_cause" -->

<!-- doc:region name="fix_log" kind="append_only" -->
## Fix Log

A later turn refreshes registration only after matching the current confirmed launch token, conversation and working directory. Registration still performs its own session identity checks. Each matching turn runs the configured command and can incur its timeout; a persistently idle session does not recover until another turn. Codex and confined-session registration are outside this fix.

The new regression failed before the change because the call count remained one; the focused session and control tests passed after it. Type checking and lint passed after narrowing the event value.
<!-- /doc:region name="fix_log" -->

<!-- doc:region name="appendix_evidence" kind="immutable" -->
## Appendix: Evidence

The failing assertion observed one registration call where two were expected after a subsequent turn. The focused Antigravity session and control suite reported 217 passed. Live deployment and end-to-end wake delivery remain to be verified.
<!-- /doc:region name="appendix_evidence" -->
