#!/usr/bin/env python3
"""Verify a Paida2 resumable Vespa checkpoint for an isolated human search session.

The search-test runtime restores only the Paida2-built Vespa index and its exact
application package. It deliberately does not import the separate legacy-derived
Judge source dump into the live Paida2 PostgreSQL schema.
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as error:
        raise SystemExit(f"invalid JSON in {path.name}: {error}") from error
    if not isinstance(value, dict):
        raise SystemExit(f"{path.name} must contain a JSON object")
    return value


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: verify_human_search_checkpoint.py EXTRACTED_CHECKPOINT_ROOT")

    root = Path(sys.argv[1]).resolve()
    snapshot = root / "snapshot"
    vespa_dir = root / "paida2-main-index" / "vespa-var"
    required = [
        snapshot / "snapshot-id.txt",
        snapshot / "resumable-manifest.json",
        snapshot / "bundle-metadata.json",
        snapshot / "index-state.json",
        snapshot / "pagerank.json",
        snapshot / "vespa-application.zip",
        snapshot / "SHA256SUMS",
        snapshot / "source-dataset.sha256",
        root / "index-state.json",
        root / "pagerank.json",
    ]
    missing = [
        str(path.relative_to(root))
        for path in required
        if not path.is_file() or path.stat().st_size == 0
    ]
    if missing:
        raise SystemExit("checkpoint is incomplete; missing: " + ", ".join(missing))
    if not vespa_dir.is_dir() or not any(vespa_dir.iterdir()):
        raise SystemExit("checkpoint Vespa data directory is missing or empty")

    snapshot_id = (snapshot / "snapshot-id.txt").read_text(encoding="utf-8").strip()
    if not snapshot_id:
        raise SystemExit("checkpoint snapshot ID is empty")

    manifest = read_json(snapshot / "resumable-manifest.json")
    metadata = read_json(snapshot / "bundle-metadata.json")
    state = read_json(root / "index-state.json")
    pagerank = read_json(root / "pagerank.json")
    if read_json(snapshot / "index-state.json") != state:
        raise SystemExit("checkpoint root and snapshot index-state copies differ")
    if read_json(snapshot / "pagerank.json") != pagerank:
        raise SystemExit("checkpoint root and snapshot PageRank copies differ")
    source = metadata.get("source") or {}
    source_manifest = manifest.get("source_dataset") or {}

    if manifest.get("snapshot_id") != snapshot_id or metadata.get("snapshot_id") != snapshot_id:
        raise SystemExit("checkpoint snapshot identity mismatch")
    if manifest.get("build_status") != "incomplete" or manifest.get("all_phases_completed") is not False:
        raise SystemExit("selected checkpoint is not explicitly marked incomplete")
    if not manifest.get("index_build_fingerprint") or manifest.get("index_build_fingerprint") != state.get("build_fingerprint"):
        raise SystemExit("checkpoint build fingerprint mismatch")
    sequence = int(state.get("checkpoint_sequence", 0))
    if sequence <= 0 or int(manifest.get("final_checkpoint_sequence", -1)) != sequence:
        raise SystemExit("checkpoint sequence mismatch")
    if pagerank.get("snapshot_id") != snapshot_id or pagerank.get("algorithm") != "host-pagerank-v1":
        raise SystemExit("checkpoint PageRank projection is missing or incompatible")

    counts = {
        "pages": int(state.get("pages_processed", 0)),
        "images": int(state.get("images_processed", 0)),
        "videos": int(state.get("videos_processed", 0)),
    }
    manifest_counts = {
        "pages": int(manifest.get("page_documents_fed", -1)),
        "images": int(manifest.get("image_documents_fed", -1)),
        "videos": int(manifest.get("video_documents_fed", -1)),
    }
    if counts != manifest_counts:
        raise SystemExit(f"checkpoint document counts mismatch: state={counts}, manifest={manifest_counts}")
    if counts["pages"] <= 0:
        raise SystemExit("checkpoint contains no confirmed page documents to search")

    source_name = source.get("artifact_name")
    source_id = source.get("artifact_id")
    source_sha = source.get("sha256")
    if not source_name or not source_id or not source_sha or source.get("snapshot_id") != snapshot_id:
        raise SystemExit("checkpoint immutable source reference is incomplete")
    sidecar_sha = (snapshot / "source-dataset.sha256").read_text(encoding="utf-8").split()[0]
    if len(source_sha) != 64 or sidecar_sha != source_sha:
        raise SystemExit("checkpoint source SHA-256 reference differs from its sidecar")
    if (
        source_manifest.get("snapshot_id") != snapshot_id
        or source_manifest.get("sha256") != source_sha
        or str(source_manifest.get("artifact_id")) != str(source_id)
        or source_manifest.get("artifact_name") != source_name
    ):
        raise SystemExit("checkpoint source references disagree between manifest and metadata")

    checked = 0
    for line in (snapshot / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, filename = line.split(None, 1)
        filename = filename.lstrip("* ")
        target = (snapshot / filename).resolve()
        if target.parent != snapshot.resolve() or not target.is_file():
            raise SystemExit(f"unsafe or missing checkpoint checksum target: {filename}")
        if sha256(target) != expected:
            raise SystemExit(f"checkpoint checksum mismatch: {filename}")
        checked += 1
    if checked < 7:
        raise SystemExit(f"checkpoint checksum manifest is incomplete: only {checked} files verified")

    app_zip = snapshot / "vespa-application.zip"
    try:
        with zipfile.ZipFile(app_zip) as archive:
            if archive.testzip() is not None:
                raise SystemExit("Vespa application ZIP contains a corrupt member")
            names = archive.namelist()
            if "services.xml" not in names or "hosts.xml" not in names or not any(name.endswith(".sd") for name in names):
                raise SystemExit("Vespa application ZIP is missing services.xml, hosts.xml, or schema files")
    except zipfile.BadZipFile as error:
        raise SystemExit(f"Vespa application ZIP is invalid: {error}") from error

    result = {
        "valid": True,
        "snapshot_id": snapshot_id,
        "evaluation_scope": "partial_index_checkpoint",
        "checkpoint_sequence": sequence,
        "pages": counts["pages"],
        "images": counts["images"],
        "videos": counts["videos"],
        "source_artifact_name": source_name,
        "source_artifact_id": source_id,
        "checksum_files_verified": checked,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
