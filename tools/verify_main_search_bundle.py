#!/usr/bin/env python3
"""Validate the complete, portable Paida2 main-search-index bundle."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


REQUIRED_FILES = (
    "source-dataset.dump",
    "vespa-index.tar.zst",
    "index-manifest.json",
    "index-state.json",
    "pagerank.json",
    "snapshot-id.txt",
    "vespa-application.zip",
    "bundle-metadata.json",
    "BUNDLE_README.md",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_bundle(root: Path) -> dict:
    root = root.resolve()
    missing = [name for name in REQUIRED_FILES if not (root / name).is_file() or (root / name).stat().st_size == 0]
    if missing:
        raise ValueError("bundle is missing required non-empty files: " + ", ".join(missing))

    snapshot_id = (root / "snapshot-id.txt").read_text(encoding="utf-8").strip()
    if not snapshot_id:
        raise ValueError("snapshot-id.txt is empty")

    manifest = json.loads((root / "index-manifest.json").read_text(encoding="utf-8"))
    state = json.loads((root / "index-state.json").read_text(encoding="utf-8"))
    pagerank = json.loads((root / "pagerank.json").read_text(encoding="utf-8"))
    metadata = json.loads((root / "bundle-metadata.json").read_text(encoding="utf-8"))

    for label, payload in (("manifest", manifest), ("checkpoint", state), ("PageRank", pagerank), ("bundle metadata", metadata)):
        if payload.get("snapshot_id") != snapshot_id:
            raise ValueError(f"{label} snapshot_id does not match snapshot-id.txt")

    fingerprint = manifest.get("index_build_fingerprint") or manifest.get("build_fingerprint")
    if not fingerprint or state.get("build_fingerprint") != fingerprint:
        raise ValueError("index build fingerprint is missing or differs between manifest and checkpoint")
    if manifest.get("build_status") != "complete" or manifest.get("all_phases_completed") is not True:
        raise ValueError("manifest does not certify completion of all index phases")
    if int(manifest.get("final_checkpoint_sequence", -1)) != int(state.get("checkpoint_sequence", 0)):
        raise ValueError("manifest final checkpoint sequence differs from bundled state")
    if pagerank.get("algorithm") != "host-pagerank-v1" or not pagerank.get("scores"):
        raise ValueError("PageRank projection is missing or incompatible")

    counts = {
        "pages": int(manifest.get("page_documents_fed", -1)),
        "images": int(manifest.get("image_documents_fed", -1)),
        "videos": int(manifest.get("video_documents_fed", -1)),
    }
    source_counts = manifest.get("source_document_counts")
    if not isinstance(source_counts, dict) or {key: int(source_counts.get(key, -1)) for key in counts} != counts:
        raise ValueError("indexed document counts do not exactly cover the source snapshot")
    for kind, expected in counts.items():
        actual = int(state.get(f"{kind}_processed", -1))
        if expected < 0 or actual != expected:
            raise ValueError(f"{kind} checkpoint count {actual} does not match manifest count {expected}")
        cursor_key = {"pages": "pages_last_url", "images": "images_last_key", "videos": "videos_last_key"}[kind]
        cursor = state.get(cursor_key)
        if expected > 0:
            if kind == "pages":
                valid_cursor = isinstance(cursor, str) and bool(cursor)
            else:
                valid_cursor = isinstance(cursor, (list, tuple)) and len(cursor) == 2 and all(bool(part) for part in cursor)
            if not valid_cursor:
                raise ValueError(f"{kind} checkpoint cursor is missing or malformed")
    if int(state.get("checkpoint_sequence", 0)) <= 0:
        raise ValueError("final checkpoint sequence is missing")

    if int(manifest.get("vespa_page_count", -1)) != counts["pages"]:
        raise ValueError("Vespa page count does not exactly match the confirmed page feed count")
    if int(manifest.get("vespa_media_count", -1)) != counts["images"] + counts["videos"]:
        raise ValueError("Vespa media count does not exactly match confirmed image+video feed counts")

    sums = root / "SHA256SUMS"
    if not sums.is_file() or sums.stat().st_size == 0:
        raise ValueError("SHA256SUMS is missing")
    verified = 0
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, filename = line.split(None, 1)
        filename = filename.lstrip("* ")
        target = (root / filename).resolve()
        if target.parent != root or not target.is_file():
            raise ValueError(f"checksum entry points to missing or unsafe file: {filename}")
        if sha256(target) != expected:
            raise ValueError(f"checksum mismatch: {filename}")
        verified += 1
    if verified < len(REQUIRED_FILES):
        raise ValueError("SHA256SUMS does not cover every required bundle file")

    return {
        "snapshot_id": snapshot_id,
        "fingerprint": fingerprint,
        "page_documents": counts["pages"],
        "image_documents": counts["images"],
        "video_documents": counts["videos"],
        "checksum_files_verified": verified,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle_dir", type=Path)
    args = parser.parse_args()
    result = validate_bundle(args.bundle_dir)
    print(json.dumps({"valid": True, **result}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
