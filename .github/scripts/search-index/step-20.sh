#!/usr/bin/env bash
set -euo pipefail

root="$RUNNER_TEMP"
snapshot="$root/snapshot"
source_dump="$snapshot/paida2-judge-snapshot.dump"
source_checksum="$snapshot/source-dataset.sha256"

required=(
  "$root/paida2-main-index/vespa-var"
  "$root/index-state.json"
  "$root/pagerank.json"
  "$snapshot/snapshot-id.txt"
  "$source_dump"
  "$source_checksum"
)
missing=()
for path in "${required[@]}"; do
  [[ -e "$path" ]] || missing+=("$path")
done
if (( ${#missing[@]} )); then
  echo "Resumable checkpoint cannot be published; required source reference/index files are missing:"
  printf ' - %s\n' "${missing[@]}"
  echo "cacheable=false" >> "$GITHUB_OUTPUT"
  exit 0
fi

[[ "$(cat "$snapshot/snapshot-id.txt")" == "$SNAPSHOT_ID" ]] || {
  echo "Snapshot ID mismatch while packaging resumable checkpoint." >&2; exit 1;
}
recorded_sha=$(awk 'NR==1 {print $1}' "$source_checksum")
[[ "$recorded_sha" == "$SOURCE_SHA256" ]] || {
  echo "Source dataset hash differs from the immutable source artifact identity." >&2; exit 1;
}

cp "$root/index-state.json" "$snapshot/index-state.json"
cp "$root/pagerank.json" "$snapshot/pagerank.json"
if [[ -s "$root/index-progress-metrics.json" ]]; then
  cp "$root/index-progress-metrics.json" "$snapshot/index-progress-metrics.json"
fi
if [[ ! -s "$snapshot/vespa-application.zip" ]]; then
  (cd "$GITHUB_WORKSPACE/deploy/vespa-main-search" && zip -qr "$snapshot/vespa-application.zip" .)
fi

python3 - "$snapshot" "$SNAPSHOT_ID" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" "$GITHUB_SHA" "$SOURCE_ARTIFACT_NAME" "$SOURCE_ARTIFACT_ID" "$SOURCE_ARTIFACT_RUN_ID" "$SOURCE_RUN_ID" "$SOURCE_SHA256" <<'PY'
import json, pathlib, sys, time
root = pathlib.Path(sys.argv[1])
(snapshot_id, run_id, attempt, commit_sha, source_name, source_id,
 source_artifact_run, source_run, source_sha) = sys.argv[2:]
state = json.loads((root / "index-state.json").read_text(encoding="utf-8"))
metrics_path = root / "index-progress-metrics.json"
metrics = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.exists() else {}
if (root / "snapshot-id.txt").read_text(encoding="utf-8").strip() != snapshot_id:
    raise SystemExit("source snapshot ID differs from workflow snapshot ID")
manifest = {
    "snapshot_id": snapshot_id,
    "build_status": "incomplete",
    "all_phases_completed": False,
    "final_checkpoint_sequence": int(state.get("checkpoint_sequence", 0)),
    "index_build_fingerprint": state.get("build_fingerprint"),
    "page_documents_fed": int(state.get("pages_processed", 0)),
    "image_documents_fed": int(state.get("images_processed", 0)),
    "video_documents_fed": int(state.get("videos_processed", 0)),
    "source_document_counts": metrics.get("source_document_counts", {}),
    "resume_cursor": {
        "pages_last_url": state.get("pages_last_url", ""),
        "images_last_key": state.get("images_last_key", ["", ""]),
        "videos_last_key": state.get("videos_last_key", ["", ""]),
    },
    "checkpoint_updated_at": state.get("checkpoint_updated_at"),
    "captured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "source_dataset": {
        "artifact_name": source_name, "artifact_id": source_id,
        "artifact_workflow_run_id": source_artifact_run,
        "original_import_run_id": source_run, "sha256": source_sha,
        "snapshot_id": snapshot_id, "retention_days": 90,
    },
    "interrupted_run": {"run_id": run_id, "attempt": attempt, "commit_sha": commit_sha},
    "progress_metrics": metrics,
}
(root / "resumable-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
metadata = {
    "snapshot_id": snapshot_id,
    "source": {
        "artifact_name": source_name, "artifact_id": source_id,
        "artifact_workflow_run_id": source_artifact_run,
        "original_import_run_id": source_run, "sha256": source_sha,
        "snapshot_id": snapshot_id, "retention_days": 90,
    },
    "build": {"commit_sha": commit_sha, "workflow_run_id": run_id, "workflow_attempt": attempt,
              "created_at_utc": manifest["captured_at_utc"], "status": "incomplete-resumable"},
}
(root / "bundle-metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
(root / "BUNDLE_README.md").write_text(
    "# Paida2 resumable search-index checkpoint\n\n"
    "This checkpoint contains the latest confirmed Vespa/index state. The immutable PostgreSQL source dataset "
    "is stored separately in the 90-day source artifact referenced by bundle-metadata.json; it is deliberately "
    "not copied into every checkpoint. Restore must fetch that exact artifact and verify its SHA-256 and snapshot ID.\n\n"
    "This bundle is incomplete and is intended for compatible continuation, not production serving. "
    "Verify SHA256SUMS and the external source reference before resume.\n",
    encoding="utf-8",
)
PY

# Validate the external source dump format, but do not package or duplicate it.
docker run --rm -v "$snapshot:/snapshot:ro" postgres:19 pg_restore --list /snapshot/paida2-judge-snapshot.dump > "$root/resumable-source-dump-contents.txt"
test -s "$root/resumable-source-dump-contents.txt"
(
  cd "$snapshot"
  find . -maxdepth 1 -type f ! -name SHA256SUMS ! -name paida2-judge-snapshot.dump ! -name source-dataset.dump -printf '%f\0' | sort -z | xargs -0 sha256sum > SHA256SUMS
)
SOURCE_SHA256="$SOURCE_SHA256" SOURCE_ARTIFACT_ID="$SOURCE_ARTIFACT_ID" SOURCE_ARTIFACT_NAME="$SOURCE_ARTIFACT_NAME" python3 tools/verify_resumable_checkpoint.py "$root"
echo "Checkpoint index state and immutable source reference verified."
echo "cacheable=true" >> "$GITHUB_OUTPUT"
echo "Checkpoint contents (source dataset is external):"
du -sh "$root/paida2-main-index/vespa-var" "$root/index-state.json" "$root/pagerank.json"
