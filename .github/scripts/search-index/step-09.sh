#!/usr/bin/env bash
set -euo pipefail
bash tools/index_checkpoint.sh unpack "$RUNNER_TEMP/paida2-checkpoint-restore/index-checkpoint.tar.zst"
rm -rf "$RUNNER_TEMP/paida2-checkpoint-restore"
