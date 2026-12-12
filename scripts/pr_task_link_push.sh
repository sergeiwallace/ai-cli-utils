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

task_gate="$(command -v pr-task-link)" || {
    echo "pre-push: refused: new branch $branch needs the task check, and pr-task-link is not on PATH" >&2
    exit 1
}

local_ref="${PRE_COMMIT_LOCAL_BRANCH:-$remote_ref}"
local_sha="${PRE_COMMIT_TO_REF:-$(git rev-parse --verify "$local_ref^{commit}")}"
printf '%s %s %s %s\n' "$local_ref" "$local_sha" "$remote_ref" 0000000000000000000000000000000000000000 |
    "$task_gate" check-push --pre-push-stdin --remote-url "$remote_url"
