#!/usr/bin/env bash
if [[ -f "$RUNNER_TEMP/resource-monitor.pid" ]]; then
  monitor_pid=$(cat "$RUNNER_TEMP/resource-monitor.pid")
  kill "$monitor_pid" 2>/dev/null || true
  sleep 1
fi
docker stop --time 120 paida2-main-postgres >/dev/null 2>&1 || true
pg_state=$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' paida2-main-postgres 2>/dev/null || echo missing)
if [[ "$pg_state" == "exited 0 false" ]]; then echo "pg_clean=true" >> "$GITHUB_OUTPUT"; else echo "pg_clean=false" >> "$GITHUB_OUTPUT"; fi
docker stop --time 180 paida2-main-vespa >/dev/null 2>&1 || true
vespa_state=$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' paida2-main-vespa 2>/dev/null || echo missing)
if [[ "$vespa_state" == "exited 0 false" ]]; then
  echo "vespa_clean=true" >> "$GITHUB_OUTPUT"
  sudo chown -R "$(id -u):$(id -g)" "$RUNNER_TEMP/paida2-main-index/vespa-var" 2>/dev/null || true
else
  echo "vespa_clean=false" >> "$GITHUB_OUTPUT"
fi
if [[ "$pg_state" == "exited 0 false" ]]; then
  sudo chown -R "$(id -u):$(id -g)" "$RUNNER_TEMP/postgres-data" 2>/dev/null || true
fi
docker rm -f paida2-main-postgres paida2-main-embeddings paida2-main-vespa >/dev/null 2>&1 || true
