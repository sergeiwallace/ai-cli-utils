#!/usr/bin/env bash
set -euo pipefail

remote_url="${2:?pre-push: no remote URL argument}"
zero=0000000000000000000000000000000000000000

new_lines=""
branches=""
while read -r local_ref local_sha remote_ref remote_sha; do
    case "$remote_ref" in
    refs/heads/wt/*) ;;
    *) continue ;;
    esac
    if [ "$local_sha" = "$zero" ] || [ "$remote_sha" != "$zero" ]; then
        continue
    fi
    new_lines+="$local_ref $local_sha $remote_ref $remote_sha"$'\n'
    branches+="${branches:+, }${remote_ref#refs/heads/}"
done

[ -n "$new_lines" ] || exit 0

task_gate="$(command -v pr-task-link)" || {
    echo "pre-push: refused: new branch $branches needs the task check, and pr-task-link is not on PATH" >&2
    exit 1
}

printf '%s' "$new_lines" | "$task_gate" check-push --pre-push-stdin --remote-url "$remote_url"
