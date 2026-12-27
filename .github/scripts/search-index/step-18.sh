#!/usr/bin/env bash
set +e
if [[ "$JOB_STATUS" == "success" ]]; then
  echo "Job succeeded; failure diagnostics are not needed."
  exit 0
fi
out="$RUNNER_TEMP/paida2-failure-diagnostics"
mkdir -p "$out/container-logs"
{
  echo "run_id=$GITHUB_RUN_ID"
  echo "run_attempt=$GITHUB_RUN_ATTEMPT"
  echo "event=$GITHUB_EVENT_NAME"
  echo "ref=$GITHUB_REF"
  echo "sha=$GITHUB_SHA"
  echo "job_status=$JOB_STATUS"
  echo "captured_at=$(date -u +%FT%TZ)"
} > "$out/run-metadata.txt"
free -h > "$out/memory.txt" 2>&1
df -h > "$out/disk.txt" 2>&1
uname -a > "$out/runner.txt" 2>&1
(docker version; docker info) > "$out/docker-info.txt" 2>&1
docker ps -a --no-trunc > "$out/docker-ps.txt" 2>&1
docker stats --no-stream > "$out/docker-stats.txt" 2>&1
for name in paida2-main-vespa paida2-main-embeddings; do
  docker inspect "$name" --format 'name={{.Name}} status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}} started={{.State.StartedAt}} finished={{.State.FinishedAt}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' > "$out/$name-inspect.txt" 2>&1
  docker logs --timestamps --details --tail 3000 "$name" > "$out/container-logs/$name.log" 2>&1
done
for endpoint in 'vespa-config|http://127.0.0.1:19071/state/v1/health' 'vespa-serving|http://127.0.0.1:8080/state/v1/health' 'e5|http://127.0.0.1:8081/health'; do
  label="${endpoint%%|*}"; url="${endpoint#*|}"
  curl -sS --max-time 10 -D "$out/$label-headers.txt" -o "$out/$label-body.txt" -w 'http_code=%{http_code}\ntime_total=%{time_total}\n' "$url" > "$out/$label-curl.txt" 2>&1 || true
done
cp "$RUNNER_TEMP/resource-monitor.log" "$out/" 2>/dev/null || true
cp "$RUNNER_TEMP/vespa-deploy-response.json" "$out/" 2>/dev/null || true
cp "$RUNNER_TEMP/vespa-serving-health.json" "$out/" 2>/dev/null || true
(journalctl -u docker --no-pager -n 1000 || true) > "$out/docker-journal.txt" 2>&1
(dmesg -T 2>/dev/null | tail -n 1000 || true) > "$out/kernel-messages.txt"
if [[ -d "$RUNNER_TEMP/snapshot" ]]; then
  find "$RUNNER_TEMP/snapshot" -maxdepth 2 -type f -printf '%p %s bytes\n' > "$out/snapshot-files.txt" 2>&1
  for f in index-manifest.json snapshot-id.txt; do
    [[ ! -f "$RUNNER_TEMP/snapshot/$f" ]] || cp "$RUNNER_TEMP/snapshot/$f" "$out/"
  done
  cp "$RUNNER_TEMP/index-state.json" "$out/" 2>/dev/null || true
  cp "$RUNNER_TEMP/index-progress-metrics.json" "$out/" 2>/dev/null || true
  cp "$RUNNER_TEMP/pagerank.json" "$out/" 2>/dev/null || true
  if [[ -s "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump" ]]; then
    stat -c 'source_dump_bytes=%s' "$RUNNER_TEMP/snapshot/paida2-judge-snapshot.dump" > "$out/source-dump-size.txt"
  elif [[ -s "$RUNNER_TEMP/snapshot/source-dataset.dump" ]]; then
    stat -c 'source_dump_bytes=%s' "$RUNNER_TEMP/snapshot/source-dataset.dump" > "$out/source-dump-size.txt"
  fi
fi
echo "Failure diagnostics collected at $out"
