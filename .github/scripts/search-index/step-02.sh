#!/usr/bin/env bash
set -euo pipefail
snapshot="$RUNNER_TEMP/snapshot"
dump="$snapshot/paida2-judge-snapshot.dump"
sidecar="$snapshot/source-dataset.sha256"
test -s "$dump"
test -s "$snapshot/snapshot-id.txt"

# Always hash the restored bytes so stale/corrupt caches fail before indexing.
actual=$(sha256sum "$dump" | awk '{print $1}')
if [[ -s "$sidecar" ]]; then
  expected=$(awk 'NR==1 {print $1}' "$sidecar")
  [[ "$expected" =~ ^[0-9a-f]{64}$ ]] || { echo "Invalid source SHA-256 sidecar." >&2; exit 1; }
  [[ "$actual" == "$expected" ]] || {
    echo "Source dataset SHA-256 mismatch; refusing to index changed/corrupt input." >&2
    exit 1
  }
else
  printf '%s  paida2-judge-snapshot.dump\n' "$actual" > "$sidecar"
fi
echo "sha256=$actual" >> "$GITHUB_OUTPUT"
stat -c '%n %s bytes' "$dump"
du -sh "$snapshot"
df -h / "$RUNNER_TEMP"
