#!/usr/bin/env bash
# Use only the trusted checkout produced by Actions in this synthetic CI job.
# Preserve the exact commit, but not the runner's worktree-specific metadata.
set -euo pipefail
if [[ $# != 3 ]]; then
  echo 'Usage: v2_ci_checkout.sh SOURCE DESTINATION EXPECTED_COMMIT' >&2
  exit 2
fi
source_dir=$1
destination=$2
expected=$3
if [[ ! "$expected" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ || -e "$destination" || -L "$destination" ]]; then
  echo 'Invalid commit or existing qualification destination' >&2
  exit 2
fi
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_NO_REPLACE_OBJECTS=1 GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=file
actual=$(git -C "$source_dir" rev-parse --verify HEAD)
if [[ "$actual" != "$expected" ]]; then
  echo 'Source commit differs from GitHub event' >&2
  exit 2
fi
# Use transport, not shared objects or a linked worktree. No network fetch.
git -c core.hooksPath=/dev/null clone --no-local --no-hardlinks --no-tags \
  --no-recurse-submodules --no-checkout --template= -- "$source_dir" "$destination"
git -C "$destination" -c core.hooksPath=/dev/null -c submodule.recurse=false checkout --detach "$expected"
[[ "$(git -C "$destination" rev-parse --verify HEAD)" == "$expected" ]]
[[ "$(git -C "$source_dir" rev-parse --verify HEAD)" == "$expected" ]]
status=$(git -C "$destination" status --porcelain --untracked-files=all)
[[ -z "$status" ]]
printf 'Standalone qualification checkout: %s\n' "$expected"
