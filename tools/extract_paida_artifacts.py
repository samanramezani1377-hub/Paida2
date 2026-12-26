#!/usr/bin/env python3
"""Extract only the validated SQLite/JSON members from downloaded source artifacts."""
import argparse
import hashlib
import json
import shutil
import zipfile
from pathlib import Path, PurePosixPath


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def extract_unique(archive_path, basename, destination):
    with zipfile.ZipFile(archive_path) as archive:
        members = [
            info for info in archive.infolist()
            if PurePosixPath(info.filename).name == basename and not info.is_dir()
        ]
        if len(members) != 1:
            raise RuntimeError(
                f"{archive_path}: expected exactly one {basename}, found {len(members)}"
            )
        info = members[0]
        destination.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info, "r") as source, destination.open("wb") as target:
            shutil.copyfileobj(source, target, length=8 * 1024 * 1024)
        return {"archive_member": info.filename, "size_bytes": destination.stat().st_size,
                "sha256": sha256(destination)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    plan = json.loads(args.source_manifest.read_text(encoding="utf-8"))
    artifacts = plan["artifacts"]
    # Artifact manifests are produced on a different ephemeral runner. Rebind
    # their archive paths to the downloaded handoff directory when needed.
    for artifact in [artifacts["paida_data"], artifacts["spam_audit_report"], *artifacts["media"]]:
        saved = Path(artifact.get("download_path", ""))
        if not saved.is_file():
            candidate = args.source_manifest.parent / "archives" / f"{artifact['name']}-{artifact['id']}.zip"
            if not candidate.is_file():
                raise FileNotFoundError(f"source archive handoff is missing: {candidate}")
            artifact["download_path"] = str(candidate)
    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)

    main_db = output / "main" / "paida.db"
    main_info = extract_unique(
        Path(artifacts["paida_data"]["download_path"]), "paida.db", main_db
    )

    media_artifacts = artifacts["media"]
    if not isinstance(media_artifacts, list) or len(media_artifacts) < 2:
        raise RuntimeError("expected both independent Media Crawler artifacts")
    media_dir = output / "media"
    manifest_dir = media_dir / "manifests"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    media_db = media_dir / "images.db"
    media_info = None
    media_manifest_infos = []
    for artifact in media_artifacts:
        media_archive = Path(artifact["download_path"])
        if artifact is media_artifacts[-1]:
            media_info = extract_unique(media_archive, "images.db", media_db)
        with zipfile.ZipFile(media_archive) as archive:
            manifests = [info for info in archive.infolist()
                         if not info.is_dir() and info.filename.startswith("outgoing/")
                         and info.filename.endswith(".json")]
            if len(manifests) != 1:
                raise RuntimeError(f"{artifact['name']}: expected one media delta manifest, found {len(manifests)}")
            manifest_path = manifest_dir / f"{artifact['name']}.json"
            with archive.open(manifests[0], "r") as source, manifest_path.open("wb") as target:
                shutil.copyfileobj(source, target, length=8 * 1024 * 1024)
        media_manifest_infos.append({
            "artifact_id": artifact["id"], "artifact_name": artifact["name"],
            "path": str(manifest_path), "archive_member": manifests[0].filename,
            "size_bytes": manifest_path.stat().st_size, "sha256": sha256(manifest_path),
        })
    if media_info is None:
        raise RuntimeError("latest media artifact did not provide images.db")

    spam_archive = Path(artifacts["spam_audit_report"]["download_path"])
    spam_dir = output / "spam-audit"
    spam_dir.mkdir(parents=True, exist_ok=True)
    spam_files = {}
    with zipfile.ZipFile(spam_archive) as archive:
        required = {"page-review.csv", "site-review.csv", "summary.json", "report.md"}
        names = {PurePosixPath(info.filename).name: info for info in archive.infolist()
                 if not info.is_dir()}
        if not required.issubset(names):
            raise RuntimeError(f"spam audit artifact missing: {sorted(required - set(names))}")
        for basename in sorted(required):
            destination = spam_dir / basename
            with archive.open(names[basename], "r") as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            spam_files[basename] = {"size_bytes": destination.stat().st_size,
                                    "sha256": sha256(destination)}

    extracted = {
        "source_artifacts": plan,
        "extracted_files": {
            "main_database": {"path": str(main_db), **main_info},
            "media_database": {"path": str(media_db), **media_info},
            "media_manifests": media_manifest_infos,
            "spam_audit": {
                name: {"path": str(spam_dir / name), **meta}
                for name, meta in spam_files.items()
            },
        },
    }
    manifest_path = output / "extracted-manifest.json"
    manifest_path.write_text(json.dumps(extracted, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "main_database_bytes": main_info["size_bytes"],
        "media_database_bytes": media_info["size_bytes"],
        "media_manifest_versions": [{"artifact": item["artifact_name"], "bytes": item["size_bytes"]}
                                    for item in media_manifest_infos],
        "spam_audit_files": spam_files,
        "manifest": str(manifest_path),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
