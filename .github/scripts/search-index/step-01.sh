#!/usr/bin/env bash
set -euo pipefail
if [[ -n "$REQUESTED_RUN_ID" ]]; then
  run_id="$REQUESTED_RUN_ID"
  item=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run_id/artifacts" --jq '.artifacts | map(select(.expired==false and (.name | startswith("paida2-judge-database-")))) | sort_by(.created_at) | last')
else
  item=$(gh api "repos/$GITHUB_REPOSITORY/actions/artifacts?per_page=100" --jq '.artifacts | map(select(.expired==false and (.name | startswith("paida2-judge-database-")))) | sort_by(.created_at) | last')
  run_id=$(jq -r '.workflow_run.id // empty' <<< "$item")
fi
name=$(jq -r '.name // empty' <<< "$item")
artifact_id=$(jq -r '.id // empty' <<< "$item")
[[ -n "$run_id" && -n "$name" && -n "$artifact_id" ]] || {
  echo "No imported PostgreSQL database artifact exists. Supply a successful Import run ID or create the database handoff first." >&2
  exit 1
}
echo "Using imported PostgreSQL database artifact $name from run $run_id"
echo "run_id=$run_id" >> "$GITHUB_OUTPUT"
echo "name=$name" >> "$GITHUB_OUTPUT"
echo "artifact_id=$artifact_id" >> "$GITHUB_OUTPUT"
