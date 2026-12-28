#!/usr/bin/env bash
# The immutable source dataset lives in one separate 90-day artifact. Index
# checkpoints carry only its artifact identity, snapshot ID and SHA-256.
set -euo pipefail
: "${RUNNER_TEMP:?}"
archive="${2:-$RUNNER_TEMP/index-checkpoint.tar.zst}"
case "${1:?pack or unpack}" in
  pack)
    full_required=(
      paida2-main-index/vespa-var
      index-state.json
      pagerank.json
      snapshot/index-state.json
      snapshot/pagerank.json
      snapshot/snapshot-id.txt
      snapshot/source-dataset.sha256
      snapshot/resumable-manifest.json
      snapshot/bundle-metadata.json
      snapshot/BUNDLE_README.md
      snapshot/SHA256SUMS
      snapshot/vespa-application.zip
    )
    full_ready=true
    for path in "${full_required[@]}"; do
      [[ -e "$RUNNER_TEMP/$path" ]] || full_ready=false
    done
    if [[ "${PAIDA_CHECKPOINT_FORMAT:-auto}" == "full" && "$full_ready" != true ]]; then
      echo "Full checkpoint requested but source-reference/index handoff files are missing." >&2
      exit 1
    fi
    if [[ "$full_ready" == true ]]; then
      if [[ -s "$RUNNER_TEMP/snapshot/index-progress-metrics.json" ]]; then
        sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -1' -cf "$archive" "${full_required[@]}" snapshot/index-progress-metrics.json
      else
        sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -1' -cf "$archive" "${full_required[@]}"
      fi
    else
      legacy_required=(paida2-main-index/vespa-var index-state.json)
      for path in "${legacy_required[@]}"; do
        [[ -e "$RUNNER_TEMP/$path" ]] || { echo "Legacy checkpoint missing $path" >&2; exit 1; }
      done
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -1' -cf "$archive" "${legacy_required[@]}"
    fi
    sudo chown "$(id -u):$(id -g)" "$archive"
    (cd "$RUNNER_TEMP" && sha256sum "$(basename "$archive")" > "$(basename "$archive").sha256")
    ;;
  unpack)
    listing=$(mktemp)
    tar --zstd -tf "$archive" > "$listing"
    if grep -qx 'snapshot/resumable-manifest.json' "$listing"; then
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive"
      sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
    elif grep -qx 'snapshot/source-dataset.dump' "$listing"; then
      # Legacy full checkpoint: preserve the currently selected source file.
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive"
      sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
      if [[ ! -s "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump" ]]; then
        cp "$RUNNER_TEMP/snapshot/source-dataset.dump" "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump"
      fi
    else
      sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive" \
        paida2-main-index/vespa-var index-state.json
      sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
    fi
    ;;
  *) echo "usage: $0 pack|unpack [archive]" >&2; exit 2 ;;
esac
