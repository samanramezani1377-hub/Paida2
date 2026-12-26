#!/usr/bin/env python3
"""Resolve and download the latest successful public Paida dataset artifacts.

The source repository is read-only. This script uses the public GitHub Actions
artifact API and never writes to the source repository.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

SOURCE_REPO = "samanramezani1377-hub/Paida"
API = f"https://api.github.com/repos/{SOURCE_REPO}"
MEDIA_RE = re.compile(r"^paida-images-v(\d+)$")



class StripCrossHostAuthorization(urllib.request.HTTPRedirectHandler):
    """Do not forward GitHub bearer credentials to the artifact blob host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            old_host = urllib.parse.urlsplit(req.full_url).netloc
            new_host = urllib.parse.urlsplit(newurl).netloc
            if old_host != new_host:
                redirected.remove_header("Authorization")
                redirected.remove_header("authorization")
        return redirected


HTTP = urllib.request.build_opener(StripCrossHostAuthorization)

def request(url: str, token: str | None = None):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Paida2-Judge-Snapshot-Importer",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    return HTTP.open(req, timeout=120)


def api_json(path: str, token: str | None):
    with request(f"{API}{path}", token) as response:
        return json.load(response)


def latest_artifacts(token: str | None):
    artifacts = []
    page = 1
    while page <= 5:
        data = api_json(f"/actions/artifacts?per_page=100&page={page}", token)
        artifacts.extend(data.get("artifacts", []))
        if len(data.get("artifacts", [])) < 100:
            break
        page += 1
    valid = [item for item in artifacts if not item.get("expired", False)]
    data_candidates = [a for a in valid if a.get("name") == "paida-data"]
    media_candidates = [
        a for a in valid if MEDIA_RE.match(a.get("name", ""))
    ]
    spam_candidates = [a for a in valid if a.get("name") == "spam-audit-report"]

    def latest_success(items, allowed_names=None):
        ordered = sorted(items, key=lambda a: a.get("created_at", ""), reverse=True)
        for artifact in ordered:
            run_id = (artifact.get("workflow_run") or {}).get("id")
            if not run_id:
                continue
            run = api_json(f"/actions/runs/{run_id}", token)
            if run.get("status") != "completed" or run.get("conclusion") != "success":
                continue
            if allowed_names and run.get("name") not in allowed_names:
                continue
            artifact = dict(artifact)
            artifact["resolved_run"] = {
                "id": run.get("id"),
                "name": run.get("name"),
                "conclusion": run.get("conclusion"),
                "head_sha": run.get("head_sha"),
                "head_branch": run.get("head_branch"),
                "created_at": run.get("created_at"),
                "updated_at": run.get("updated_at"),
            }
            return artifact
        return None

    main = latest_success(data_candidates, {"Crawl", "Measure", "Spam Scan"})
    spam = latest_success(spam_candidates, {"Spam Scan"})
    media_versions = {}
    for candidate in media_candidates:
        version = int(MEDIA_RE.match(candidate["name"]).group(1))
        media_versions.setdefault(version, []).append(candidate)
    media = []
    for version in sorted(media_versions):
        selected = latest_success(media_versions[version], {"Media Crawler"})
        if selected is not None:
            media.append(selected)
    missing = [name for name, value in (
        ("paida-data", main),
        ("spam-audit-report", spam),
        ("paida-images-v*", media),
    ) if not value]
    if missing:
        raise RuntimeError(f"No latest successful, non-expired source artifact for: {', '.join(missing)}")
    return {"source_repository": SOURCE_REPO, "resolved_at": datetime.utcnow().isoformat() + "Z",
            "artifacts": {"paida_data": main, "spam_audit_report": spam, "media": media}}


def sha256_file(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def download(artifact: dict, out_dir: Path, token: str | None):
    artifact_id = artifact["id"]
    name = artifact["name"]
    target = out_dir / f"{name}-{artifact_id}.zip"
    url = f"{API}/actions/artifacts/{artifact_id}/zip"
    last_error = None
    for attempt in range(4):
        try:
            with request(url, token) as response, target.open("wb") as output:
                total = int(response.headers.get("Content-Length", "0") or 0)
                done = 0
                next_notice = 512 * 1024 * 1024
                while chunk := response.read(8 * 1024 * 1024):
                    output.write(chunk)
                    done += len(chunk)
                    if done >= next_notice:
                        print(f"{name}: downloaded {done:,}/{total or '?'} bytes", flush=True)
                        next_notice += 512 * 1024 * 1024
            artifact = dict(artifact)
            artifact["download_path"] = str(target)
            artifact["download_size_bytes"] = target.stat().st_size
            artifact["sha256"] = sha256_file(target)
            print(f"{name}: complete ({target.stat().st_size:,} bytes, sha256={artifact['sha256']})", flush=True)
            return artifact
        except Exception as error:
            last_error = error
            target.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"failed downloading artifact {artifact_id} ({name}): {last_error}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("source-artifacts"))
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--plan-file", type=Path, help="Immutable source plan from the prepare stage")
    parser.add_argument("--manifest-out", type=Path, default=Path("source-artifacts/source-artifacts.json"))
    args = parser.parse_args()
    token = os.environ.get("PAIDA_SOURCE_READ_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("No source PAT configured; using the current workflow token for public source-repository reads.", flush=True)
    if args.plan_file:
        plan = json.loads(args.plan_file.read_text(encoding="utf-8"))
        if plan.get("source_repository") != SOURCE_REPO:
            raise RuntimeError("artifact plan belongs to an unexpected source repository")
    else:
        plan = latest_artifacts(token)
    artifacts = plan["artifacts"]
    print("Selected latest successful source artifacts:")
    for key, selected in artifacts.items():
        items = selected if isinstance(selected, list) else [selected]
        for artifact in items:
            run = artifact["resolved_run"]
            print(f"  {key}: {artifact['name']} id={artifact['id']} "
                  f"size={artifact['size_in_bytes']:,} run={run['id']} ({run['name']}) "
                  f"commit={run['head_sha']}")
    required = sum(int(item["size_in_bytes"]) for selected in artifacts.values()
                   for item in (selected if isinstance(selected, list) else [selected]))
    args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
    args.manifest_out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.plan_only:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return
    free = shutil.disk_usage(args.output_dir.parent if args.output_dir.parent.exists() else Path(".")).free
    min_free = max(20 * 1024**3, int(1.5 * required))
    print(f"Download capacity check: free_disk={free/1024**3:.1f} GiB, "
          f"required_free>={min_free/1024**3:.1f} GiB, "
          f"compressed_source={required/1024**3:.1f} GiB")
    if free < min_free:
        raise RuntimeError(
            f"Not enough free disk for source download: {free/1024**3:.1f} GiB available, "
            f"{min_free/1024**3:.1f} GiB required."
        )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for key, selected in list(artifacts.items()):
        artifacts[key] = ([download(item, args.output_dir, token) for item in selected]
                          if isinstance(selected, list) else download(selected, args.output_dir, token))
    args.manifest_out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"source manifest: {args.manifest_out}")


if __name__ == "__main__":
    main()
