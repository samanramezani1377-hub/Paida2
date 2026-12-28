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
  [[ "$(sha256sum "$restore_dir/source-dataset.dump" | awk '{print $1}')" == "$SOURCE_SHA256" ]] || {
    echo "Completed bundle source dataset differs from selected immutable source." >&2; exit 1;
  }
  echo "Restored completed index state for the exact verified source snapshot."
elif [[ "$CHECKPOINT_KIND" == "resumable" && -s "$archive" ]]; then
  if [[ -s "$archive.sha256" ]]; then
    (cd "$restore_dir" && sha256sum --check index-checkpoint.tar.zst.sha256)
  fi
  listing="$restore_dir/files.txt"
  tar --zstd -tf "$archive" > "$listing"
  if grep -qx 'snapshot/source-dataset.dump' "$listing"; then
    # Older full checkpoints embedded a duplicate source dump. Verify it once
    # against the selected immutable source, then discard the duplicate.
    bash tools/index_checkpoint.sh unpack "$archive"
    test "$(cat "$RUNNER_TEMP/snapshot/snapshot-id.txt")" = "$SNAPSHOT_ID"
    (cd "$RUNNER_TEMP/snapshot" && sha256sum --check SHA256SUMS)
    legacy_sha=$(sha256sum "$RUNNER_TEMP/snapshot/source-dataset.dump" | awk '{print $1}')
    [[ "$legacy_sha" == "$SOURCE_SHA256" ]] || {
      echo "Legacy checkpoint embeds a different source dataset; refusing restore." >&2; exit 1;
    }
    rm -f "$RUNNER_TEMP/snapshot/source-dataset.dump"
  elif grep -qx 'snapshot/resumable-manifest.json' "$listing"; then
    bash tools/index_checkpoint.sh unpack "$archive"
    test "$(cat "$RUNNER_TEMP/snapshot/snapshot-id.txt")" = "$SNAPSHOT_ID"
    (cd "$RUNNER_TEMP/snapshot" && sha256sum --check SHA256SUMS)
    SOURCE_SHA256="$SOURCE_SHA256" SOURCE_ARTIFACT_ID="$SOURCE_ARTIFACT_ID" SOURCE_ARTIFACT_NAME="$SOURCE_ARTIFACT_NAME" \
      python3 tools/verify_resumable_checkpoint.py "$RUNNER_TEMP"
  else
    echo "Restoring legacy Vespa-only checkpoint; the durable source artifact remains authoritative."
    sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive" \
      paida2-main-index/vespa-var index-state.json
    sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
  fi
else
  echo "The selected index artifact does not match the expected complete/resumable format." >&2
  exit 1
fi
rm -rf "$restore_dir"
