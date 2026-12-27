#!/usr/bin/env bash
set -euo pipefail
out="$RUNNER_TEMP/paida2-resource-telemetry"
mkdir -p "$out"
log="$RUNNER_TEMP/resource-monitor.log"
if [[ -s "$log" ]]; then
  cp "$log" "$out/resource-monitor.log"
  awk '
    /^HOST_CPU_TICKS / {
      total=0
      for (i=3; i<=10; i++) total += $i
      idle=$6+$7
      if (seen && total>prev_total) {
        pct=100*(total-prev_total-(idle-prev_idle))/(total-prev_total)
        host_sum+=pct
        if (host_n==0 || pct>host_peak) host_peak=pct
        host_n++
      }
      prev_total=total
      prev_idle=idle
      seen=1
    }
    /^CONTAINER paida2-main-embeddings / {
      for (i=3; i<=NF; i++) if ($i ~ /^CPU=/) {
        value=$i
        sub(/^CPU=/,"",value)
        sub(/%$/,"",value)
        if (value ~ /^[0-9]+([.][0-9]+)?$/) {
          value+=0
          embed_sum+=value
          if (embed_n==0 || value>embed_peak) embed_peak=value
          embed_n++
        }
      }
    }
    END {
      printf "host_cpu_average_percent=%.2f\nhost_cpu_peak_percent=%.2f\nhost_cpu_intervals=%d\n", host_n?host_sum/host_n:0, host_peak, host_n
      printf "embedding_cpu_average_percent=%.2f\nembedding_cpu_peak_percent=%.2f\nembedding_cpu_samples=%d\n", embed_n?embed_sum/embed_n:0, embed_peak, embed_n
    }
  ' "$out/resource-monitor.log" > "$out/summary.txt"
else
  echo "No resource-monitor samples were captured." > "$out/summary.txt"
fi
{
  echo "### CPU resource telemetry"
  echo
  echo 'CPU values are sampled approximately every 2 seconds.'
  echo
  echo '~~~text'
  cat "$out/summary.txt"
  echo '~~~'
} >> "$GITHUB_STEP_SUMMARY"
