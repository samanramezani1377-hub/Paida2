#!/usr/bin/env bash
# Pack or unpack the resumable index checkpoint (Vespa data plus builder state).
# A tarball keeps permissions, ownership and empty directories; a plain artifact does not.
set -euo pipefail
: "${RUNNER_TEMP:?}"
archive="${2:-$RUNNER_TEMP/index-checkpoint.tar.zst}"
case "${1:?pack or unpack}" in
  pack)
    sudo tar --numeric-owner -C "$RUNNER_TEMP" -I 'zstd -T0 -3' -cf "$archive" \
      paida2-main-index/vespa-var index-state.json
    sudo chown "$(id -u):$(id -g)" "$archive"
    ;;
  unpack)
    sudo tar --numeric-owner -C "$RUNNER_TEMP" -I zstd -xpf "$archive"
    sudo chown "$(id -u):$(id -g)" "$RUNNER_TEMP/index-state.json"
    ;;
  *) echo "usage: $0 pack|unpack [archive]" >&2; exit 2 ;;
esac
