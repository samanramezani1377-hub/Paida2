#!/usr/bin/env bash
set -euo pipefail
# Let build_main_search_index.py select embedding concurrency from live runner resources.
# Explicit PAIDA_INDEX_EMBED_WORKERS remains available for controlled CI experiments.
exec python3 tools/build_main_search_index.py --database-url "$PAIDA_DATABASE_URL" \
  --vespa-url "$PAIDA_VESPA_URL" --embedding-url "$PAIDA_EMBEDDING_URL" \
  --state-file "$RUNNER_TEMP/index-state.json" \
  --pagerank-file "$RUNNER_TEMP/pagerank.json" \
  --output "$RUNNER_TEMP/snapshot/index-manifest.json"
