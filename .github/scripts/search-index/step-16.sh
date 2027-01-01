#!/usr/bin/env bash
set -euo pipefail
bash "$GITHUB_WORKSPACE/tools/settle_vespa.sh" "$RUNNER_TEMP/paida2-main-index/vespa-var"
docker stop --time 180 paida2-main-vespa
snapshot="$RUNNER_TEMP/snapshot"
test -s "$snapshot/paida2-judge-snapshot.dump"
test -s "$snapshot/index-manifest.json"
test -s "$RUNNER_TEMP/index-state.json"
test -s "$RUNNER_TEMP/pagerank.json"
test -s "$snapshot/snapshot-id.txt"
[[ "$(cat "$snapshot/snapshot-id.txt")" == "$SNAPSHOT_ID" ]]
actual_source_sha=$(sha256sum "$snapshot/paida2-judge-snapshot.dump" | awk '{print $1}')
[[ "$actual_source_sha" == "$SOURCE_SHA256" ]] || { echo "Final bundle source dataset hash mismatch." >&2; exit 1; }
cp "$snapshot/paida2-judge-snapshot.dump" "$snapshot/source-dataset.dump"
cp "$RUNNER_TEMP/index-state.json" "$snapshot/index-state.json"
cp "$RUNNER_TEMP/pagerank.json" "$snapshot/pagerank.json"
(cd deploy/vespa-main-search && zip -qr "$snapshot/vespa-application.zip" .)
sudo tar --numeric-owner --zstd -cf "$snapshot/vespa-index.tar.zst" -C "$RUNNER_TEMP/paida2-main-index/vespa-var" .
sudo chown "$(id -u):$(id -g)" "$snapshot/vespa-index.tar.zst"
# Validate every portable archive before publishing.
docker run --rm -v "$snapshot:/snapshot:ro" postgres:19 pg_restore --list /snapshot/source-dataset.dump > "$RUNNER_TEMP/source-dump-contents.txt"
test -s "$RUNNER_TEMP/source-dump-contents.txt"
tar --zstd -tf "$snapshot/vespa-index.tar.zst" > "$RUNNER_TEMP/vespa-archive-contents.txt"
test -s "$RUNNER_TEMP/vespa-archive-contents.txt"
unzip -t "$snapshot/vespa-application.zip"
cat > "$snapshot/BUNDLE_README.md" <<'EOF'
# Paida2 main search-index bundle

This immutable bundle contains the imported PostgreSQL source dataset, the complete Vespa data directory, the exact Vespa application package, the host PageRank projection, the final builder checkpoint, manifests, provenance and SHA-256 checksums.

## Identity and compatibility

The snapshot-id.txt file is canonical. It must match index-manifest.json, index-state.json, pagerank.json and bundle-metadata.json. Never mix files from different snapshot IDs or builder fingerprints.

## Verify

Run sha256sum --check SHA256SUMS, python3 tools/verify_main_search_bundle.py ., tar --zstd -tf vespa-index.tar.zst, unzip -t vespa-application.zip, and pg_restore --list source-dataset.dump before restore.

## Restore overview

1. Create a PostgreSQL database and restore source-dataset.dump with pg_restore --exit-on-error --no-owner --no-acl.
2. Start the Vespa image version recorded in index-manifest.json, mount the extracted vespa-index.tar.zst contents at /opt/vespa/var, and allow Vespa to recover its transaction log.
3. Deploy vespa-application.zip through the Vespa configserver prepare/activate endpoint.
4. Check Vespa config and serving health, then compare live document counts with the manifest before enabling search traffic.
5. Keep index-state.json and pagerank.json with this snapshot for audit and future compatible continuation; never resume with a different snapshot or fingerprint.

The bundle is a self-contained data and application handoff; it does not contain runtime secrets, user accounts, or embedding inference model weights. The runtime must provide the configured multilingual E5-small embedding service for query embeddings.
EOF
jq -n --arg snapshot_id "$SNAPSHOT_ID" \
  --arg source_artifact_name "$SOURCE_ARTIFACT_NAME" \
  --arg source_artifact_id "$SOURCE_ARTIFACT_ID" \
  --arg source_artifact_run_id "$SOURCE_ARTIFACT_RUN_ID" \
  --arg source_run_id "$SOURCE_RUN_ID" \
  --arg source_sha256 "$SOURCE_SHA256" \
  --arg commit_sha "$GITHUB_SHA" \
  --arg workflow_run_id "$GITHUB_RUN_ID" \
  --arg workflow_attempt "$GITHUB_RUN_ATTEMPT" \
  --arg created_at_utc "$(date -u +%FT%TZ)" \
  --arg vespa_image "vespaengine/vespa:8.763.13" \
  '{snapshot_id:$snapshot_id,source:{artifact_name:$source_artifact_name,artifact_id:$source_artifact_id,artifact_workflow_run_id:$source_artifact_run_id,original_import_run_id:$source_run_id,sha256:$source_sha256,retention_days:90},build:{commit_sha:$commit_sha,workflow_run_id:$workflow_run_id,workflow_attempt:$workflow_attempt,created_at_utc:$created_at_utc,vespa_image:$vespa_image}}' \
  > "$snapshot/bundle-metadata.json"
cd "$snapshot"
find . -maxdepth 1 -type f ! -name SHA256SUMS -printf '%f\0' | sort -z | xargs -0 sha256sum > SHA256SUMS
sha256sum --check SHA256SUMS
python3 "$GITHUB_WORKSPACE/tools/verify_main_search_bundle.py" "$snapshot"
snapshot_id=$(cat snapshot-id.txt)
echo "id=$snapshot_id" >> "$GITHUB_OUTPUT"
