#!/usr/bin/env bash
set -euo pipefail
# Vespa replays its transaction log, so save even after an unclean stop.
if [[ -d "$RUNNER_TEMP/paida2-main-index/vespa-var" && -s "$RUNNER_TEMP/index-state.json" ]]; then
  echo "cacheable=true" >> "$GITHUB_OUTPUT"
  echo "Checkpoint state: $(cat "$RUNNER_TEMP/index-state.json")"
else
  echo "cacheable=false" >> "$GITHUB_OUTPUT"
  echo "No confirmed batch yet; nothing to save."
fi
