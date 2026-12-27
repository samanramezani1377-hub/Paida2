#!/usr/bin/env bash
set -euo pipefail
# exec lets the runner's cancellation signal reach the builder itself.
export PAIDA_INDEX_EMBED_WORKERS=8
echo "Embedding worker override: PAIDA_INDEX_EMBED_WORKERS=$PAIDA_INDEX_EMBED_WORKERS"
exec python3 tools/build_main_search_index.py --database-url "$PAIDA_DATABASE_URL" \
  --vespa-url "$PAIDA_VESPA_URL" --embedding-url "$PAIDA_EMBEDDING_URL" \
  --state-file "$RUNNER_TEMP/index-state.json" \
  --pagerank-file "$RUNNER_TEMP/pagerank.json" \
  --output "$RUNNER_TEMP/snapshot/index-manifest.json"
