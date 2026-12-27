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
    /^CONTAINER / {
      name=$2
      cpu=""
      mem=""
      for (i=3; i<=NF; i++) {
        if ($i ~ /^CPU=/) {
          cpu=$i; sub(/^CPU=/,"",cpu); sub(/%$/,"",cpu)
        }
        if ($i ~ /^MEM_PCT=/) {
          mem=$i; sub(/^MEM_PCT=/,"",mem); sub(/%$/,"",mem)
        }
      }
      if (cpu ~ /^[0-9]+([.][0-9]+)?$/) {
        cpu+=0
        cpu_sum[name]+=cpu
        if (!(name in cpu_n) || cpu>cpu_peak[name]) cpu_peak[name]=cpu
        cpu_n[name]++
      }
      if (mem ~ /^[0-9]+([.][0-9]+)?$/) {
        mem+=0
        mem_sum[name]+=mem
        if (!(name in mem_n) || mem>mem_peak[name]) mem_peak[name]=mem
        mem_n[name]++
      }
    }
    END {
      printf "host_cpu_average_percent=%.2f\nhost_cpu_peak_percent=%.2f\nhost_cpu_intervals=%d\n", host_n?host_sum/host_n:0, host_peak, host_n
      for (name in cpu_n) {
        printf "%s_cpu_average_percent=%.2f\n%s_cpu_peak_percent=%.2f\n%s_cpu_samples=%d\n",
          name, cpu_sum[name]/cpu_n[name], name, cpu_peak[name], name, cpu_n[name]
      }
      for (name in mem_n) {
        printf "%s_memory_percent_average=%.2f\n%s_memory_percent_peak=%.2f\n",
          name, mem_sum[name]/mem_n[name], name, mem_peak[name]
      }
    }
  ' "$out/resource-monitor.log" > "$out/summary.txt"
else
  echo "No resource-monitor samples were captured." > "$out/summary.txt"
fi
{
  echo "### CPU and memory resource telemetry"
  echo
  echo 'Host CPU is calculated from /proc/stat deltas; container CPU and memory are sampled approximately every 2 seconds.'
  echo
  echo '~~~text'
  cat "$out/summary.txt"
  echo '~~~'
} >> "$GITHUB_STEP_SUMMARY"
