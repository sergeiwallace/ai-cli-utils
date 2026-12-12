#!/usr/bin/env bash
set -euo pipefail

remote_ref="${PRE_COMMIT_REMOTE_BRANCH:-}"
case "$remote_ref" in
refs/heads/wt/*) ;;
*) exit 0 ;;
esac
remote_url="${PRE_COMMIT_REMOTE_URL:?pre-push: PRE_COMMIT_REMOTE_URL is unset}"
branch="${remote_ref#refs/heads/}"

rc=0
git ls-remote --exit-code "$remote_url" "$remote_ref" >/dev/null || rc=$?
case "$rc" in
0) exit 0 ;;
2) ;;
*)
    echo "pre-push: refused: new branch $branch: could not read whether $remote_url has it (git ls-remote exited $rc)" >&2
    exit 1
    ;;
esac

common="$(git rev-parse --path-format=absolute --git-common-dir)"
task_gate="$(dirname "$(dirname "$common")")/ai-harness/scripts/pr_task_link.py"
if [ ! -x "$task_gate" ]; then
    echo "pre-push: refused: new branch $branch needs the task check, and $task_gate is missing or not executable" >&2
    exit 1
fi

local_ref="${PRE_COMMIT_LOCAL_BRANCH:-$remote_ref}"
local_sha="${PRE_COMMIT_TO_REF:-$(git rev-parse --verify "$local_ref^{commit}")}"
printf '%s %s %s %s\n' "$local_ref" "$local_sha" "$remote_ref" 0000000000000000000000000000000000000000 |
    "$task_gate" check-push --pre-push-stdin --remote-url "$remote_url"
