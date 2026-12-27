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
import json
import os
from pathlib import Path
import build_main_search_index as builder

state_path = Path(os.environ["RUNNER_TEMP"]) / "index-state.json"
expected_snapshot = os.environ["SNAPSHOT_ID"]
raw = json.loads(state_path.read_text(encoding="utf-8"))
state = builder.read_state(state_path, expected_snapshot)
pages = int(state.get("pages_processed", 0))
images = int(state.get("images_processed", 0))
videos = int(state.get("videos_processed", 0))
total = pages + images + videos
if total <= 0:
    raise SystemExit(
        "Restored checkpoint contains no confirmed indexed documents; "
        "refusing to resume an empty or unconfirmed checkpoint."
    )
if pages > 0 and not state.get("pages_last_url"):
    raise SystemExit("Checkpoint page progress is missing its resume cursor.")
for kind, count in (("images", images), ("videos", videos)):
    cursor = state.get(f"{kind}_last_key")
    if count > 0 and not (isinstance(cursor, list) and len(cursor) == 2 and all(cursor)):
        raise SystemExit(f"Checkpoint {kind} progress is missing its composite cursor.")
print(
    "Verified resumable checkpoint:",
    f"snapshot_id={expected_snapshot}",
    f"build_fingerprint={raw.get('build_fingerprint')}",
    f"pages={pages}",
    f"images={images}",
    f"videos={videos}",
    f"checkpoint_sequence={state.get('checkpoint_sequence', 'legacy')}",
)
PY
else
  echo "::error::Checkpoint is incomplete: state file and Vespa data must either both exist or both be absent. Refusing to combine partial state with a fresh index."
  exit 1
fi
