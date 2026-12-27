#!/usr/bin/env python3
"""Verify a resumable Paida2 handoff before publishing it."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: verify_resumable_checkpoint.py RUNNER_TEMP")
    root = Path(sys.argv[1]).resolve()
    snapshot = root / "snapshot"
    required = [
        root / "paida2-main-index" / "vespa-var",
        root / "index-state.json",
        root / "pagerank.json",
        snapshot / "source-dataset.dump",
        snapshot / "snapshot-id.txt",
        snapshot / "resumable-manifest.json",
        snapshot / "bundle-metadata.json",
        snapshot / "BUNDLE_README.md",
        snapshot / "SHA256SUMS",
        snapshot / "vespa-application.zip",
    ]
    missing = [str(path.relative_to(root)) for path in required if not path.exists() or (path.is_file() and path.stat().st_size == 0)]
    if missing:
        raise SystemExit("resumable handoff is incomplete; missing: " + ", ".join(missing))

    snapshot_id = (snapshot / "snapshot-id.txt").read_text(encoding="utf-8").strip()
    state = json.loads((root / "index-state.json").read_text(encoding="utf-8"))
    manifest = json.loads((snapshot / "resumable-manifest.json").read_text(encoding="utf-8"))
    metadata = json.loads((snapshot / "bundle-metadata.json").read_text(encoding="utf-8"))
    pagerank = json.loads((root / "pagerank.json").read_text(encoding="utf-8"))

    if not snapshot_id:
        raise SystemExit("snapshot ID is empty")
    if manifest.get("snapshot_id") != snapshot_id or metadata.get("snapshot_id") != snapshot_id:
        raise SystemExit("snapshot ID mismatch in resumable manifest/metadata")
    if manifest.get("build_status") != "incomplete" or manifest.get("all_phases_completed") is not False:
        raise SystemExit("resumable manifest must explicitly identify an incomplete build")
    if manifest.get("index_build_fingerprint") != state.get("build_fingerprint"):
        raise SystemExit("resumable manifest fingerprint differs from checkpoint state")
    if int(manifest.get("final_checkpoint_sequence", -1)) != int(state.get("checkpoint_sequence", 0)):
        raise SystemExit("resumable manifest sequence differs from checkpoint state")
    for kind in ("pages", "images", "videos"):
        if int(manifest.get(f"{kind[:-1] if kind != 'videos' else 'video'}_documents_fed", -1)) < 0:
            # Counts are checked explicitly below; this branch protects missing fields.
            raise SystemExit(f"resumable manifest is missing {kind} progress")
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
        raise SystemExit(f"resumable document counts mismatch: state={counts}, manifest={manifest_counts}")
    if pagerank.get("snapshot_id") != snapshot_id or pagerank.get("algorithm") != "host-pagerank-v1":
        raise SystemExit("PageRank projection is missing or belongs to a different snapshot")

    verified = 0
    for line in (snapshot / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, filename = line.split(None, 1)
        filename = filename.lstrip("* ")
        target = (snapshot / filename).resolve()
        if target.parent != snapshot or not target.is_file():
            raise SystemExit(f"unsafe or missing checksum target: {filename}")
        if sha256(target) != expected:
            raise SystemExit(f"checksum mismatch: {filename}")
        verified += 1
    if verified < 7:
        raise SystemExit(f"too few files covered by SHA256SUMS: {verified}")

    print(json.dumps({
        "valid": True,
        "snapshot_id": snapshot_id,
        "checkpoint_sequence": counts["pages"] and int(state.get("checkpoint_sequence", 0)),
        "pages": counts["pages"],
        "images": counts["images"],
        "videos": counts["videos"],
        "source_dump_bytes": (snapshot / "source-dataset.dump").stat().st_size,
        "checksum_files_verified": verified,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
