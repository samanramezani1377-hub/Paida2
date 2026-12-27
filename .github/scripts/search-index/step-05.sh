#!/usr/bin/env bash
set -euo pipefail
started=$SECONDS
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" \
  -v "$RUNNER_TEMP/snapshot:/snapshot:ro" postgres:19 \
  pg_restore -h 127.0.0.1 -U paida -d paida2_search_index --exit-on-error --no-owner --no-acl \
  /snapshot/paida2-judge-snapshot.dump
echo "PostgreSQL restore elapsed: $((SECONDS-started))s"
