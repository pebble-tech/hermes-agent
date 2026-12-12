#!/usr/bin/env bash
# Push the gate-tested ops-overlay and main to origin in one atomic push.
# Usage: push-sync-branches.sh <gate report> <candidate sha> <ops-overlay sha> <origin main sha> <origin ops-overlay sha>
#
# The candidate and ops-overlay shas are the ones the build job made; the origin shas are what
# origin had before the build job rebased. It refuses unless local main is the candidate the gate
# report names and local ops-overlay is the one build made. Each ref is leased on its pre-rebase
# origin sha, so if either moved since the build fetched, origin refuses and neither ref moves.
# Branch names come from OPS_OVERLAY_BRANCH and INTEGRATION_BRANCH.
set -euo pipefail

report="${1:?gate report}"
candidate_sha="${2:?candidate sha}"
ops_sha="${3:?ops-overlay sha}"
origin_main_sha="${4:-}"
origin_ops_sha="${5:-}"
main="${INTEGRATION_BRANCH:?}"
ops="${OPS_OVERLAY_BRANCH:?}"

local_main="$(git rev-parse --verify "refs/heads/$main")"
local_ops="$(git rev-parse --verify "refs/heads/$ops")"
report_sha="$(jq -r .candidate "$report")"
if [ "$local_main" != "$candidate_sha" ] || [ "$report_sha" != "$candidate_sha" ]; then
  echo "::error::refusing to push: local $main is $local_main, the gate report names $report_sha, build made $candidate_sha"
  exit 1
fi
if [ "$local_ops" != "$ops_sha" ]; then
  echo "::error::refusing to push: local $ops is $local_ops, build made $ops_sha"
  exit 1
fi
# An empty lease would mean "the ref must not exist"; a missing sha is a broken build output.
for sha in "$origin_main_sha" "$origin_ops_sha"; do
  if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::refusing to push: pre-rebase origin sha '$sha' is not a commit sha"
    exit 1
  fi
done

git push --atomic \
  "--force-with-lease=refs/heads/$ops:$origin_ops_sha" \
  "--force-with-lease=refs/heads/$main:$origin_main_sha" \
  origin "refs/heads/$ops:refs/heads/$ops" "refs/heads/$main:refs/heads/$main"
