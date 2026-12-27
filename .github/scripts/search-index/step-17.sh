#!/usr/bin/env bash
set -euo pipefail
bundle="$RUNNER_TEMP/published-bundle-verification"
sha256sum --check "$bundle/SHA256SUMS"
python3 tools/verify_main_search_bundle.py "$bundle"
tar --zstd -tf "$bundle/vespa-index.tar.zst" >/dev/null
unzip -t "$bundle/vespa-application.zip"
docker run --rm -v "$bundle:/bundle:ro" postgres:19 pg_restore --list /bundle/source-dataset.dump >/dev/null
echo "Published artifact was downloaded and independently verified."
