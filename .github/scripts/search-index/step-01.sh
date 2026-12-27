#!/usr/bin/env bash
set -euo pipefail

# Prefer the long-lived immutable copy for an explicitly selected Import run.
all_artifacts=$(gh api --paginate "repos/$GITHUB_REPOSITORY/actions/artifacts?per_page=100" --jq '.artifacts[]')
if [[ -n "$REQUESTED_RUN_ID" ]]; then
  durable_prefix="paida2-source-dataset-${REQUESTED_RUN_ID}-"
  item=$(jq -sc --arg prefix "$durable_prefix" 'map(select(.expired==false and (.name | startswith($prefix)))) | sort_by(.created_at) | last // empty' <<< "$all_artifacts")
  if [[ -n "$item" ]]; then
    source_run_id="$REQUESTED_RUN_ID"
    source_is_durable=true
  else
    item=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$REQUESTED_RUN_ID/artifacts" --jq '.artifacts | map(select(.expired==false and (.name | startswith("paida2-judge-database-")))) | sort_by(.created_at) | last')
    source_run_id="$REQUESTED_RUN_ID"
    source_is_durable=false
  fi
else
  # Compare the newest durable copy with the newest original Import handoff;
  # a newer Import run must take precedence over an older saved dataset.
  item=$(jq -sc 'map(select(.expired==false and ((.name | startswith("paida2-source-dataset-")) or (.name | startswith("paida2-judge-database-"))))) | sort_by(.created_at) | last // empty' <<< "$all_artifacts")
  name_candidate=$(jq -r '.name // empty' <<< "$item")
  if [[ "$name_candidate" == paida2-source-dataset-* ]]; then
    source_run_id=$(jq -r '.name | capture("^paida2-source-dataset-(?<run>[0-9]+)-").run' <<< "$item")
    source_is_durable=true
  else
    source_run_id=$(jq -r '.workflow_run.id // empty' <<< "$item")
    source_is_durable=false
  fi
fi
run_id=$(jq -r '.workflow_run.id // empty' <<< "$item")
name=$(jq -r '.name // empty' <<< "$item")
artifact_id=$(jq -r '.id // empty' <<< "$item")
if [[ "$source_is_durable" == true ]]; then
  cache_name="paida2-judge-database-$source_run_id"
else
  cache_name="$name"
fi
[[ -n "$run_id" && -n "$name" && -n "$artifact_id" && -n "$source_run_id" ]] || {
  echo "No non-expired imported or durable PostgreSQL source artifact exists. The original 3-day handoff may have expired before it was preserved." >&2
  exit 1
}
echo "Using source artifact $name (artifact run $run_id; original Import run $source_run_id; cache identity $cache_name; durable=$source_is_durable)"
{
  echo "run_id=$run_id"
  echo "name=$name"
  echo "artifact_id=$artifact_id"
  echo "source_run_id=$source_run_id"
  echo "source_is_durable=$source_is_durable"
  echo "cache_name=$cache_name"
} >> "$GITHUB_OUTPUT"
