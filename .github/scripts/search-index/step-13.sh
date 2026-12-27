#!/usr/bin/env bash
set -Eeuo pipefail
diagnostics() {
  rc=$?
  echo "::group::Container and runner diagnostics (exit $rc)"
  free -h || true
  df -h / "$RUNNER_TEMP" || true
  docker ps -a --no-trunc || true
  for name in paida2-main-postgres paida2-main-vespa paida2-main-embeddings; do
    echo "===== $name inspect ====="
    docker inspect "$name" --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}} started={{.State.StartedAt}} finished={{.State.FinishedAt}}' 2>&1 || true
    echo "===== $name logs ====="
    docker logs --timestamps "$name" 2>&1 | tail -n 500 || true
  done
  echo "::endgroup::"
  return "$rc"
}
trap diagnostics ERR
echo "Runner resources before service startup:"
free -h
df -h / "$RUNNER_TEMP"
index_store="$RUNNER_TEMP/paida2-main-index"
mkdir -p "$index_store/vespa-var" "$RUNNER_TEMP/embedding-cache"
echo "Using ephemeral standard-runner index state at $index_store"
# The Vespa container is ephemeral; its snapshot-scoped state is checkpointed in Actions cache.
sudo chown -R 1000:1000 "$index_store/vespa-var"
sudo chmod 0755 "$index_store/vespa-var"
docker run -d --name paida2-main-vespa --hostname vespa --privileged \
  --ulimit nofile=65535:65535 -p 8080:8080 -p 19071:19071 \
  -v "$index_store/vespa-var:/opt/vespa/var" vespaengine/vespa:8.763.13
docker run -d --name paida2-main-embeddings -p 8081:80 \
  -v "$RUNNER_TEMP/embedding-cache:/data" \
  ghcr.io/huggingface/text-embeddings-inference:cpu-1.10 \
  --model-id intfloat/multilingual-e5-small --max-client-batch-size 128
# Sample host and per-container CPU/RAM every 2 seconds. The embeddings
# container row isolates inference-service CPU from Vespa and PostgreSQL.
nohup bash -c 'while true; do
  printf "===== %s =====\n" "$(date -u +%FT%TZ)"
  awk '/^cpu / {print "HOST_CPU_TICKS " $0}' /proc/stat
  awk '/MemAvailable:/ {print "HOST_MEM_AVAILABLE " $2 " kB"}' /proc/meminfo
  docker stats --no-stream --format "CONTAINER {{.Name}} CPU={{.CPUPerc}} MEM={{.MemUsage}} MEM_PCT={{.MemPerc}}" paida2-main-postgres paida2-main-vespa paida2-main-embeddings 2>&1 || true
  sleep 2
done' > "$RUNNER_TEMP/resource-monitor.log" 2>&1 < /dev/null &
echo $! > "$RUNNER_TEMP/resource-monitor.pid"
config=0; embed=0
# Vespa's serving endpoint does not become healthy until its application
# package is deployed. Wait only for configserver and E5 here; the next step
# deploys the application and then verifies serving health.
for attempt in $(seq 1 120); do
  config=0; embed=0
  curl -fsS --max-time 5 http://127.0.0.1:19071/state/v1/health >/dev/null && config=1 || true
  curl -fsS --max-time 5 http://127.0.0.1:8081/health >/dev/null && embed=1 || true
  if [[ "$config" == 1 && "$embed" == 1 ]]; then
    echo "Vespa configserver and E5 embedding endpoints are healthy; serving will be checked after application deployment."
    docker stats --no-stream paida2-main-vespa paida2-main-embeddings || true
    trap - ERR
    exit 0
  fi
  for name in paida2-main-vespa paida2-main-embeddings; do
    state=$(docker inspect "$name" --format '{{.State.Status}}' 2>/dev/null || echo missing)
    if [[ "$state" != "running" ]]; then
      echo "Container $name entered state $state before becoming healthy."
      docker logs --timestamps "$name" 2>&1 | tail -n 500 || true
      docker inspect "$name" --format '{{json .State}}' || true
      exit 1
    fi
  done
  if (( attempt % 6 == 0 )); then
    echo "Waiting for Vespa configserver and E5: attempt=$attempt/120 config=$config E5=$embed"
    free -h
  fi
  sleep 10
done
echo "Timed out waiting for Vespa configserver/E5 endpoints after 20 minutes."
exit 1
