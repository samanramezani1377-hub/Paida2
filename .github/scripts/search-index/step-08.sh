#!/usr/bin/env bash
set -euo pipefail
prefix="paida2-main-index-checkpoint-${SNAPSHOT_ID}-"
item=$(gh api --paginate "repos/$GITHUB_REPOSITORY/actions/artifacts?per_page=100" --jq '.artifacts[]' \
  | jq -sc --arg prefix "$prefix" 'map(select(.expired==false and (.name | startswith($prefix)))) | sort_by(.created_at) | last // empty')
if [[ -n "$item" ]]; then
  echo "name=$(jq -r .name <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "run_id=$(jq -r .workflow_run.id <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "Resuming from checkpoint artifact $(jq -r .name <<< "$item")."
else
  echo "No checkpoint artifact yet; trying the legacy cache."
fi
