#!/usr/bin/env bash
set -euo pipefail
checkpoint_prefix="paida2-main-index-checkpoint-${SNAPSHOT_ID}-"
complete_name="paida2-main-search-index-${SNAPSHOT_ID}"
item=$(gh api --paginate "repos/$GITHUB_REPOSITORY/actions/artifacts?per_page=100" --jq '.artifacts[]' \
  | jq -sc --arg checkpoint_prefix "$checkpoint_prefix" --arg complete_name "$complete_name" '
      map(select(.expired==false and
        ((.name | startswith($checkpoint_prefix)) or .name == $complete_name)))
      | map(select((.size_in_bytes // 0) > 0 and (.workflow_run.id // 0) > 0))
      | sort_by([.created_at, .id]) | last // empty')
if [[ -n "$item" ]]; then
  name=$(jq -r .name <<< "$item")
  if [[ "$name" == "$complete_name" ]]; then kind=complete; else kind=resumable; fi
  echo "name=$name" >> "$GITHUB_OUTPUT"
  echo "run_id=$(jq -r .workflow_run.id <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "kind=$kind" >> "$GITHUB_OUTPUT"
  echo "artifact_id=$(jq -r .id <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "artifact_created_at=$(jq -r .created_at <<< "$item")" >> "$GITHUB_OUTPUT"
  echo "Resuming automatically from latest non-expired $kind index artifact $name (ID $(jq -r .id <<< "$item"))."
else
  echo "No resumable or completed index artifact yet; trying the legacy cache."
fi
