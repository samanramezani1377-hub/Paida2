#!/usr/bin/env bash
set -euo pipefail
(cd deploy/vespa-main-search && zip -qr "$RUNNER_TEMP/app.zip" .)
deploy_status=$(curl --silent --show-error --retry 5 --retry-delay 5 \
  -o "$RUNNER_TEMP/vespa-deploy-response.json" \
  -w '%{http_code}' -X POST -H "Content-Type: application/zip" \
  --data-binary @"$RUNNER_TEMP/app.zip" \
  http://127.0.0.1:19071/application/v2/tenant/default/prepareandactivate)
echo "Vespa application deployment HTTP status: $deploy_status"
cat "$RUNNER_TEMP/vespa-deploy-response.json"
[[ "$deploy_status" =~ ^2 ]] || {
  echo "Vespa rejected the primary search application package (HTTP $deploy_status)." >&2
  exit 1
}
for attempt in $(seq 1 180); do
  serving_status=$(curl --silent --show-error --max-time 5 \
    -o "$RUNNER_TEMP/vespa-serving-health.json" \
    -w '%{http_code}' http://127.0.0.1:8080/state/v1/health || true)
  if [[ "$serving_status" == "200" ]]; then
    echo "Vespa serving endpoint is healthy after application deployment."
    cat "$RUNNER_TEMP/vespa-serving-health.json"
    exit 0
  fi
  if (( attempt % 6 == 0 )); then
    echo "Waiting for Vespa serving health: attempt=$attempt/180 HTTP=$serving_status"
    docker logs --tail 80 paida2-main-vespa 2>&1 || true
  fi
  sleep 10
done
echo "Vespa serving endpoint did not become healthy after application deployment." >&2
cat "$RUNNER_TEMP/vespa-serving-health.json" 2>/dev/null || true
exit 1
