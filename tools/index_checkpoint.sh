#!/usr/bin/env bash
# Pack/unpack a resumable handoff: source snapshot + Vespa data + exact builder state.
set -euo pipefail
: "${RUNNER_TEMP:?}"
archive="${2:-$RUNNER_TEMP/index-checkpoint.tar.zst}"
case "${1:?pack or unpack}" in
  pack)
    required=(
      paida2-main-index/vespa-var
      index-state.json
      pagerank.json
      snapshot/source-dataset.dump
      snapshot/snapshot-id.txt
      snapshot/resumable-manifest.json
      snapshot/bundle-metadata.json
      snapshot/BUNDLE_README.md
      snapshot/SHA256SUMS
      snapshot/vespa-application.zip
    )
    for path in "${required[@]}"; do
      [[ -e "$RUNNER_TEMP/$path" ]] || { echo "Checkpoint package missing $path" >&2; exit 1; }
    done
    if [[ -s "$RUNNER_TEMP/snapshot/index-progress-metrics.json" ]]; then
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -1' -cf "$archive" "${required[@]}" snapshot/index-progress-metrics.json
    else
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -1' -cf "$archive" "${required[@]}"
    fi
    sudo chown "$(id -u):$(id -g)" "$archive"
    (cd "$RUNNER_TEMP" && sha256sum "$(basename "$archive")" > "$(basename "$archive").sha256")
    ;;
  unpack)
    sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive"
    sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
    [[ -s "$RUNNER_TEMP/snapshot/source-dataset.dump" ]] || {
      echo "Resumable checkpoint has no immutable source dataset." >&2; exit 1;
    }
    cp "$RUNNER_TEMP/snapshot/source-dataset.dump" "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump"
    ;;
  *) echo "usage: $0 pack|unpack [archive]" >&2; exit 2 ;;
esac
