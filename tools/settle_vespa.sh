#!/usr/bin/env bash
# Ask Vespa to flush and fuse its indexes, then wait for disk usage to settle so
# that packaged checkpoints carry as little superseded data as possible.
# Only Vespa removes files; this script never deletes index data itself.
set -uo pipefail
var="${1:?vespa var directory}"
container="${2:-paida2-main-vespa}"
usage() { sudo du -sm "$var" 2>/dev/null | cut -f1; }
report() { sudo du -h --max-depth=4 "$var" 2>/dev/null | sort -rh | head -n 20; df -h /; }

echo "Vespa disk usage before flush:"; report
if ! docker exec "$container" /opt/vespa/bin/vespa-proton-cmd --local triggerFlush; then
  echo "::warning::Vespa flush request failed; packaging without settling."
  exit 0
fi
previous=$(usage); stable=0
for _ in $(seq 1 30); do
  sleep 30
  current=$(usage)
  delta=$(( ${current:-0} - ${previous:-0} ))
  echo "vespa-var=${current} MiB (change ${delta} MiB)"
  if (( ${delta#-} < 100 )); then stable=$((stable + 1)); else stable=0; fi
  (( stable >= 6 )) && break
  previous=$current
done
echo "Vespa disk usage after flush:"; report
exit 0
