#!/usr/bin/env python3
"""Prepare a Judge-compatible view of a verified resumable Paida2 checkpoint."""
from __future__ import annotations
import hashlib, json, shutil, sys, zipfile
from pathlib import Path

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit("usage: prepare_judge_checkpoint.py CHECKPOINT_ROOT SOURCE_ROOT OUTPUT_ROOT")
    checkpoint, source_root, output = map(lambda x: Path(x).resolve(), sys.argv[1:])
    archive = checkpoint / "index-checkpoint.tar.zst"
    checksum = checkpoint / "index-checkpoint.tar.zst.sha256"
    if not archive.is_file() or not checksum.is_file():
        raise SystemExit("checkpoint archive or SHA-256 sidecar is missing")
    expected_archive_sha = checksum.read_text().split()[0]
    if sha256(archive) != expected_archive_sha:
        raise SystemExit("checkpoint archive SHA-256 mismatch")
    # Reject unsafe archive paths before extraction.
    import subprocess
    listing = subprocess.check_output(["tar", "--zstd", "-tf", str(archive)], text=True).splitlines()
    if any(p.startswith("/") or ".." in Path(p).parts for p in listing):
        raise SystemExit("checkpoint archive contains an unsafe path")
    subprocess.run(["tar", "--zstd", "-xf", str(archive), "-C", str(checkpoint)], check=True)
    archive.unlink()  # free disk space; its checksum is already verified
    root = checkpoint
    manifest_path = root / "snapshot/resumable-manifest.json"
    metadata_path = root / "snapshot/bundle-metadata.json"
    state_path = root / "index-state.json"
    pagerank_path = root / "pagerank.json"
    vespa_dir = root / "paida2-main-index/vespa-var"
    app_zip = root / "snapshot/vespa-application.zip"
    required = [manifest_path, metadata_path, state_path, pagerank_path, vespa_dir, app_zip]
    if any(not p.exists() or (p.is_file() and p.stat().st_size == 0) for p in required):
        raise SystemExit("checkpoint is legacy or incomplete; required full resumable files are missing")
    manifest = json.loads(manifest_path.read_text())
    metadata = json.loads(metadata_path.read_text())
    state = json.loads(state_path.read_text())
    pagerank = json.loads(pagerank_path.read_text())
    sid = (root / "snapshot/snapshot-id.txt").read_text().strip()
    if not sid or manifest.get("snapshot_id") != sid or metadata.get("snapshot_id") != sid:
        raise SystemExit("checkpoint snapshot identity mismatch")
    if manifest.get("build_status") != "incomplete" or manifest.get("all_phases_completed") is not False:
        raise SystemExit("selected checkpoint is not explicitly marked incomplete")
    if manifest.get("index_build_fingerprint") != state.get("build_fingerprint"):
        raise SystemExit("checkpoint fingerprint mismatch")
    if int(manifest.get("final_checkpoint_sequence", -1)) != int(state.get("checkpoint_sequence", 0)):
        raise SystemExit("checkpoint sequence mismatch")
    if pagerank.get("snapshot_id") != sid or pagerank.get("algorithm") != "host-pagerank-v1":
        raise SystemExit("checkpoint PageRank data is incompatible")
    source = metadata.get("source", {})
    source_manifest = manifest.get("source_dataset", {})
    if source_manifest.get("snapshot_id") != sid or source_manifest.get("sha256") != source.get("sha256"):
        raise SystemExit("resumable manifest source identity differs from bundle metadata")
    counts = {"pages": int(state.get("pages_processed", 0)), "images": int(state.get("images_processed", 0)), "videos": int(state.get("videos_processed", 0))}
    manifest_counts = {"pages": int(manifest.get("page_documents_fed", -1)), "images": int(manifest.get("image_documents_fed", -1)), "videos": int(manifest.get("video_documents_fed", -1))}
    if counts != manifest_counts:
        raise SystemExit("checkpoint document counts differ from resumable manifest")
    source_name = source.get("artifact_name")
    source_run = str(source.get("original_import_run_id") or source.get("run_id") or "")
    source_sha = source.get("sha256")
    if not source_name or not source_run or not source_sha or source.get("snapshot_id") != sid:
        raise SystemExit("checkpoint source artifact reference is incomplete")
    dump = source_root / "paida2-judge-snapshot.dump"
    if not dump.is_file() or sha256(dump) != source_sha:
        raise SystemExit("downloaded immutable source dataset does not match checkpoint SHA-256")
    sidecar = root / "snapshot/source-dataset.sha256"
    if not sidecar.is_file() or sidecar.read_text().split()[0] != source_sha:
        raise SystemExit("checkpoint source checksum sidecar mismatch")
    sums = root / "snapshot/SHA256SUMS"
    if not sums.is_file():
        raise SystemExit("checkpoint SHA256SUMS is missing")
    checked = 0
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, filename = line.split(None, 1)
        filename = filename.lstrip("* ")
        target = (root / "snapshot" / filename).resolve()
        if target.parent != (root / "snapshot").resolve() or not target.is_file() or sha256(target) != expected:
            raise SystemExit("checkpoint file checksum failed: " + filename)
        checked += 1
    if checked < 7:
        raise SystemExit("checkpoint checksum manifest is incomplete")
    # Ensure this exact application package defines every Judge profile before allowing evaluation.
    required_profiles = {
        "bm25_only", "bm25_pagerank", "hybrid_no_pagerank",
        "hybrid_full_no_pagerank", "hybrid_full_no_spam",
        "hybrid_full_no_quality", "hybrid_full_no_trust",
        "hybrid_full_no_authority", "hybrid_full",
    }
    with zipfile.ZipFile(app_zip) as zf:
        texts = []
        for name in zf.namelist():
            if name.endswith((".sd", ".profile", ".xml")):
                try: texts.append(zf.read(name).decode("utf-8", "replace"))
                except Exception: pass
    app_text = "\n".join(texts)
    missing = sorted(name for name in required_profiles if name not in app_text)
    if missing:
        raise SystemExit("checkpoint Vespa application lacks required Judge ranking profiles: " + ", ".join(missing))
    output.mkdir(parents=True, exist_ok=True)
    shutil.move(str(dump), output / "source-dataset.dump")
    shutil.copy2(state_path, output / "index-state.json")
    shutil.copy2(pagerank_path, output / "pagerank.json")
    shutil.copy2(root / "snapshot/snapshot-id.txt", output / "snapshot-id.txt")
    # Stream straight into zstd: an intermediate .tar would double the disk use.
    subprocess.run(["tar", "-I", "zstd -T0 -1", "-cf", str(output / "vespa-index.tar.zst"),
                    "-C", str(vespa_dir), "."], check=True)
    shutil.rmtree(vespa_dir)
    judge_manifest = {
        "snapshot_id": sid, "judge_schema_version": 2,
        "ranking_profiles": sorted(required_profiles),
        "build_status": "incomplete", "all_phases_completed": False,
        "index_build_fingerprint": state.get("build_fingerprint"),
        "final_checkpoint_sequence": int(state.get("checkpoint_sequence", 0)),
        "page_documents_fed": int(state.get("pages_processed", 0)),
        "image_documents_fed": int(state.get("images_processed", 0)),
        "video_documents_fed": int(state.get("videos_processed", 0)),
        "source_document_counts": manifest.get("source_document_counts", {}),
        "evaluation_scope": "partial_index_checkpoint",
    }
    (output / "index-manifest.json").write_text(json.dumps(judge_manifest, indent=2))
    files = ["source-dataset.dump", "index-state.json", "pagerank.json", "snapshot-id.txt", "vespa-index.tar.zst", "index-manifest.json"]
    with (output / "SHA256SUMS").open("w") as f:
        for name in files: f.write(f"{sha256(output/name)}  {name}\n")
    print(json.dumps({"snapshot_id": sid, "source_artifact_name": source_name,
                      "source_run_id": source_run, "pages": judge_manifest["page_documents_fed"],
                      "images": judge_manifest["image_documents_fed"],
                      "videos": judge_manifest["video_documents_fed"]}, indent=2))

if __name__ == "__main__":
    main()
