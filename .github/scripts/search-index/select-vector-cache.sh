#!/usr/bin/env bash
# Newest embedding cache artifact, from either the index build or the backfill.
set -euo pipefail
item=$(gh api --paginate "repos/$GITHUB_REPOSITORY/actions/artifacts?per_page=100" --jq '.artifacts[]' \
  | jq -sc 'map(select(.expired==false and (.name | startswith("paida2-embedding-cache-"))))
      | sort_by([.created_at, .id]) | last // empty')
if [[ -n "$item" ]]; then
  echo "name=$(jq -r .name <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "run_id=$(jq -r .workflow_run.id <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "Reusing $(jq -r .name <<< "$item")."
else
  echo "No embedding cache artifact yet; starting an empty one."
fi
