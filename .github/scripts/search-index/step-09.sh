#!/usr/bin/env bash
set -euo pipefail
restore_dir="$RUNNER_TEMP/paida2-checkpoint-restore"
archive="$restore_dir/index-checkpoint.tar.zst"
test -d "$restore_dir"

if [[ "$CHECKPOINT_KIND" == "complete" ]]; then
  echo "Validating and restoring the last completed portable index bundle."
  (cd "$restore_dir" && sha256sum --check SHA256SUMS)
  python3 tools/verify_main_search_bundle.py "$restore_dir"
  tar --zstd -tf "$restore_dir/vespa-index.tar.zst" >/dev/null
  mkdir -p "$RUNNER_TEMP/paida2-main-index/vespa-var"
  sudo tar --numeric-owner --zstd -xpf "$restore_dir/vespa-index.tar.zst" \
    -C "$RUNNER_TEMP/paida2-main-index/vespa-var"
  cp "$restore_dir/index-state.json" "$RUNNER_TEMP/index-state.json"
  cp "$restore_dir/pagerank.json" "$RUNNER_TEMP/pagerank.json"
  test "$(cat "$restore_dir/snapshot-id.txt")" = "$SNAPSHOT_ID"
  test "$(cat "$RUNNER_TEMP/snapshot/snapshot-id.txt")" = "$SNAPSHOT_ID"
  echo "Restored completed index state and Vespa data for the exact source snapshot."
elif [[ "$CHECKPOINT_KIND" == "resumable" && -s "$archive" ]]; then
  if [[ -s "$archive.sha256" ]]; then
    (cd "$restore_dir" && sha256sum --check index-checkpoint.tar.zst.sha256)
  fi
  # Older checkpoints contain only vespa-var + index-state; accept them once,
  # then the next interrupted run upgrades them to the complete handoff format.
  if tar --zstd -tf "$archive" | grep -qx 'snapshot/source-dataset.dump'; then
    bash tools/index_checkpoint.sh unpack "$archive"
    test "$(cat "$RUNNER_TEMP/snapshot/snapshot-id.txt")" = "$SNAPSHOT_ID"
    (cd "$RUNNER_TEMP/snapshot" && sha256sum --check SHA256SUMS)
    python3 tools/verify_resumable_checkpoint.py "$RUNNER_TEMP"
  else
    echo "Restoring legacy Vespa-only checkpoint; the durable source artifact remains the authoritative dataset."
    sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive" \
      paida2-main-index/vespa-var index-state.json
    sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
  fi
else
  echo "The selected index artifact does not match the expected complete/resumable format." >&2
  exit 1
fi
rm -rf "$restore_dir"
