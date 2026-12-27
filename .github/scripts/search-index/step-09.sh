#!/usr/bin/env bash
set -euo pipefail
restore_dir="$RUNNER_TEMP/paida2-checkpoint-restore"
archive="$restore_dir/index-checkpoint.tar.zst"
test -s "$archive"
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
rm -rf "$restore_dir"
