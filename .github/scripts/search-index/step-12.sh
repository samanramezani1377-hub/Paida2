#!/usr/bin/env bash
set -euo pipefail
free -h
df -h / "$RUNNER_TEMP"
available_bytes=$(df -B1 --output=avail "$RUNNER_TEMP" | tail -n 1 | tr -d ' ')
available_memory_kb=$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)
minimum_disk=$((3 * 1024 * 1024 * 1024))
minimum_memory_kb=$((2 * 1024 * 1024))
if (( available_bytes < minimum_disk )); then
  echo "Insufficient disk space before Vespa/indexing: available=$available_bytes required=$minimum_disk bytes." >&2
  exit 1
fi
if (( available_memory_kb < minimum_memory_kb )); then
  echo "Insufficient available memory before Vespa/indexing: available=${available_memory_kb}KiB required=${minimum_memory_kb}KiB." >&2
  exit 1
fi
