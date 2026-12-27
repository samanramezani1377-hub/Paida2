#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$RUNNER_TEMP/postgres-data"
docker run -d --name paida2-main-postgres --network host \
  -e POSTGRES_USER=paida -e POSTGRES_PASSWORD="$PGPASSWORD" \
  -e POSTGRES_DB=paida2_search_index \
  -v "$RUNNER_TEMP/postgres-data:/var/lib/postgresql" postgres:19
for attempt in $(seq 1 60); do
  if docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
    pg_isready -h 127.0.0.1 -U paida -d paida2_search_index >/dev/null 2>&1; then
    break
  fi
  if (( attempt == 60 )); then docker logs --tail 300 paida2-main-postgres || true; exit 1; fi
  sleep 2
done
