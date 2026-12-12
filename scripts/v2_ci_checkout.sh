#!/usr/bin/env bash
# Use only the trusted checkout produced by Actions in this synthetic CI job.
# Preserve the exact commit, but not the runner's worktree-specific metadata.
set -euo pipefail
if [[ $# != 3 && ( $# != 4 || "${4:-}" != --release-tags ) ]]; then
  echo 'Usage: v2_ci_checkout.sh SOURCE DESTINATION EXPECTED_COMMIT [--release-tags]' >&2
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
# Full regression also checks historical publication tags. Require the genuine
# tag objects in the trusted source; do not create or rewrite tags.
# v1.0.0 is annotated; the published historical RC is a lightweight tag.
release_tags=(v1.0.0 v1.0.0-rc.1)
release_tag_type() {
  case "$1" in
    v1.0.0) printf tag ;;
    v1.0.0-rc.1) printf commit ;;
    *) return 2 ;;
  esac
}
if [[ "${4:-}" == --release-tags ]]; then
  for tag in "${release_tags[@]}"; do
    if [[ "$(git -C "$source_dir" cat-file -t "refs/tags/$tag" 2>/dev/null)" != "$(release_tag_type "$tag")" ]]; then
      echo "Missing or wrong-type historical release tag: $tag" >&2
      exit 2
    fi
  done
fi
# Use transport, not shared objects or a linked worktree. No network fetch.
git -c core.hooksPath=/dev/null clone --no-local --no-hardlinks --no-tags \
  --no-recurse-submodules --no-checkout --template= -- "$source_dir" "$destination"
if [[ "${4:-}" == --release-tags ]]; then
  git -C "$destination" -c core.hooksPath=/dev/null fetch --no-tags --no-recurse-submodules \
    -- "$source_dir" refs/tags/v1.0.0:refs/tags/v1.0.0 refs/tags/v1.0.0-rc.1:refs/tags/v1.0.0-rc.1
  for tag in "${release_tags[@]}"; do
    [[ "$(git -C "$destination" cat-file -t "refs/tags/$tag")" == "$(release_tag_type "$tag")" ]]
    [[ "$(git -C "$destination" rev-parse "refs/tags/$tag")" == "$(git -C "$source_dir" rev-parse "refs/tags/$tag")" ]]
  done
fi
git -C "$destination" -c core.hooksPath=/dev/null -c submodule.recurse=false checkout --detach "$expected"
[[ "$(git -C "$destination" rev-parse --verify HEAD)" == "$expected" ]]
[[ "$(git -C "$source_dir" rev-parse --verify HEAD)" == "$expected" ]]
status=$(git -C "$destination" status --porcelain --untracked-files=all)
[[ -z "$status" ]]
printf 'Standalone qualification checkout: %s\n' "$expected"
