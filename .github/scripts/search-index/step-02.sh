#!/usr/bin/env bash
set -euo pipefail
test -s "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump"
test -s "$RUNNER_TEMP/snapshot/snapshot-id.txt"
stat -c '%n %s bytes' "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump"
du -sh "$RUNNER_TEMP/snapshot"
df -h / "$RUNNER_TEMP"
