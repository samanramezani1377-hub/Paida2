#!/usr/bin/env bash
# Runs a command and, if it fails, repeats its errors as a GitHub annotation.
set -uo pipefail
log=$(mktemp)
"$@" 2>&1 | tee "$log"
rc=${PIPESTATUS[0]}
if [[ $rc -ne 0 ]]; then
  text=$(grep -E -A8 '^(error|warning)|panicked|FAILED|^failures' "$log" | head -n 60 | sed 's/%/%25/g' | awk '{printf "%s%%0A", $0}')
  echo "::error title=$1 $2::$text"
fi
exit "$rc"
