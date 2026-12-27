#!/usr/bin/env bash
set -euo pipefail
state_file="$RUNNER_TEMP/index-state.json"
vespa_dir="$RUNNER_TEMP/paida2-main-index/vespa-var"
has_state=false
has_vespa=false
[[ ! -s "$state_file" ]] || has_state=true
if [[ -d "$vespa_dir" ]] && find "$vespa_dir" -mindepth 1 -print -quit | grep -q .; then
  has_vespa=true
fi

if [[ "$has_state" == false && "$has_vespa" == false ]]; then
  if [[ "$ALLOW_INITIAL_BUILD" != "true" ]]; then
    echo "::error::No resumable index checkpoint exists. For the one-time initial build, explicitly enable allow_initial_build; otherwise this workflow refuses to start from zero."
    exit 1
  fi
  echo "Explicit first-build approval received for snapshot $SNAPSHOT_ID."
  mkdir -p "$vespa_dir"
elif [[ "$has_state" == true && "$has_vespa" == true ]]; then
  PYTHONPATH=tools python3 - <<'PY'
