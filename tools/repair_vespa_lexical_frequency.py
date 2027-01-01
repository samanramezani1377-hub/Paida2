#!/usr/bin/env python3
"""Repair lexical Vespa fields in an existing Paida2 index without touching vectors.

The source is the exact immutable Paida2 snapshot paired with the restored index
checkpoint. Updates are idempotent partial document updates; embedding is never
called and the existing embedding tensor is never assigned.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local
from urllib.parse import quote

import psycopg
import requests
import zstandard

from judge_text import index_stem_text, surface_text

FINGERPRINT = "paida2-main-v6-e5-small-384-tf-preserving-adaptive-feed-host-pagerank-vespa-8.763.13"
OLD_FINGERPRINTS = {
    "paida2-main-v5-e5-small-384-adaptive-feed-host-pagerank-judge-ablation-vespa-8.763.13",
    "paida2-main-v4-e5-small-384-host-pagerank-judge-ablation-vespa-8.763.13",
}
_tls = local()


def stable_id(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}\0{value}".encode("utf-8")).hexdigest()


def session() -> requests.Session:
    value = getattr(_tls, "session", None)
    if value is None:
        value = requests.Session()
        value.headers.update({"Content-Type": "application/json"})
        _tls.session = value
    return value


def update_document(vespa_url: str, document_id: str, fields: dict) -> None:
    endpoint = (
        f"{vespa_url.rstrip('/')}/document/v1/paida/paida/docid/"
        f"{quote(document_id, safe='')}"
    )
    payload = {"fields": {name: {"assign": value} for name, value in fields.items()}}
    last_error = None
    for attempt in range(6):
        try:
            # Document v1: PUT is a partial update; POST would put a whole document.
            response = session().put(endpoint, json=payload, timeout=120)
            if response.status_code in (429, 500, 502, 503, 504, 507):
                last_error = RuntimeError(f"transient Vespa HTTP {response.status_code}: {response.text[:2000]}")
                time.sleep(min(2 ** attempt, 20))
                continue
            if response.status_code >= 400:
                raise RuntimeError(
                    f"Vespa partial update failed for {document_id}: "
                    f"HTTP {response.status_code}: {response.text[:1000]}"
                )
            return
        except requests.RequestException as exc:
            last_error = exc
            if attempt < 5:
                time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"Vespa partial update failed for {document_id}: {last_error}")


def save_state(path: Path, state: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    with temporary.open("r+b") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def page_fields(row, body: str) -> dict:
    url, host, title, description, anchor = row
    title, description, host = title or "", description or "", host or ""
    body = body[:100_000]
    return {
        "domain": index_stem_text(host.replace(".", " ")),
        "domain_surface": surface_text(host.replace(".", " ")),
        "title": index_stem_text(title),
        "title_surface": surface_text(title),
        "description": index_stem_text(description),
        "description_surface": surface_text(description),
        "body": index_stem_text(body),
        "body_surface": surface_text(body),
        "anchor": index_stem_text(anchor or ""),
        "anchor_surface": surface_text(anchor or ""),
    }


def media_fields(host: str, title: str, description: str) -> dict:
    host, title, description = host or "", title or "", description or ""
    return {
        "domain": index_stem_text(host.replace(".", " ")),
        "domain_surface": surface_text(host.replace(".", " ")),
        "title": index_stem_text(title),
        "title_surface": surface_text(title),
        "description": index_stem_text(description),
        "description_surface": surface_text(description),
    }


def apply_batch(pool, vespa_url, operations, state_path, state, kind, cursor):
    futures = [
        pool.submit(update_document, vespa_url, document_id, fields)
        for document_id, fields in operations
    ]
    for future in futures:
        future.result()
    progress = state.setdefault("lexical_repair", {})
    progress[f"{kind}_cursor"] = cursor
    progress[f"{kind}_updated"] = int(progress.get(f"{kind}_updated", 0)) + len(operations)
    progress["updated_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(state_path, state)
    print(f"Lexical repair {kind}: updated={progress[f'{kind}_updated']:,}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--vespa-url", required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--workers", type=int, default=24)
    args = parser.parse_args()

    state = json.loads(args.state_file.read_text(encoding="utf-8"))
    old_fingerprint = state.get("build_fingerprint")
    if old_fingerprint not in OLD_FINGERPRINTS and old_fingerprint != FINGERPRINT:
        raise RuntimeError(f"unsupported index fingerprint for lexical repair: {old_fingerprint!r}")
    if state.get("lexical_repair", {}).get("complete") is True:
        if state.get("build_fingerprint") == FINGERPRINT:
            print("This checkpoint has already completed lexical term-frequency repair.")
            return
        raise RuntimeError("inconsistent completed lexical-repair marker and fingerprint")

    pages_end = state.get("pages_last_url") or ""
    images_end = tuple(state.get("images_last_key") or ["", ""])
    videos_end = tuple(state.get("videos_last_key") or ["", ""])
    if not pages_end:
        raise RuntimeError("index checkpoint has no indexed page cursor")
    if int(state.get("pages_processed", 0)) <= 0:
        raise RuntimeError("index checkpoint reports no indexed pages")

    vespa_health = requests.get(f"{args.vespa_url.rstrip('/')}/state/v1/health", timeout=30)
    vespa_health.raise_for_status()
    decompressor = zstandard.ZstdDecompressor()
    progress = state.setdefault("lexical_repair", {})
    page_cursor = progress.get("pages_cursor", "")
    image_cursor = tuple(progress.get("images_cursor") or ["", ""])
    video_cursor = tuple(progress.get("videos_cursor") or ["", ""])

    with psycopg.connect(args.database_url) as conn, ThreadPoolExecutor(max_workers=args.workers) as pool:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        snapshot = conn.execute("""
            SELECT snapshot_id FROM judge_snapshot.snapshot_imports
            WHERE import_status='complete' ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        if not snapshot or snapshot[0] != state.get("snapshot_id"):
            raise RuntimeError("source snapshot ID does not match the restored Vespa checkpoint")

        pages = conn.cursor(name="lexical_repair_pages")
        pages.itersize = args.batch_size
        pages.execute("""
            SELECT p.url, COALESCE(p.host,''), COALESCE(p.title,''), COALESCE(p.description,''),
                   COALESCE((
                     SELECT string_agg(a.anchor_text, ' ')
                     FROM (
                       SELECT DISTINCT ao.anchor_text
                       FROM judge_snapshot.anchor_observations ao
                       WHERE md5(ao.target)=md5(p.url) AND ao.target=p.url
                         AND ao.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
                         AND (EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=ao.source)
                              OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr
                                        WHERE sr.host=ao.source AND sr.spam < 25))
                         AND regexp_replace(lower(ao.source),
                           '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
                           ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
                       ORDER BY ao.anchor_text LIMIT 20
                     ) a
                   ), ''), p.body_z
            FROM judge_snapshot.pages p
            WHERE p.body_z IS NOT NULL AND octet_length(p.body_z)>0
              AND p.url>%s AND p.url<=%s
            ORDER BY p.url
        """, (page_cursor, pages_end))
        while True:
            rows = pages.fetchmany(args.batch_size)
            if not rows:
                break
            operations = []
            for url, host, title, description, anchor, body_z in rows:
                body = decompressor.decompress(bytes(body_z), max_output_size=64 * 1024 * 1024).decode("utf-8", "replace")
                if not body.strip() and not title.strip():
                    continue
                operations.append((stable_id("page", url), page_fields(
                    (url, host, title, description, anchor), body
                )))
            if operations:
                apply_batch(pool, args.vespa_url, operations, args.state_file, state,
                            "pages", rows[-1][0])
        pages.close()

        media_specs = (
            ("images", "media_images", "image_url", "alt", images_end, image_cursor),
            ("videos", "media_videos", "video_url", "description", videos_end, video_cursor),
        )
        for kind, table, media_url_col, description_col, end_key, start_key in media_specs:
            cursor = start_key
            cur = conn.cursor(name=f"lexical_repair_{kind}")
            cur.itersize = args.batch_size
            cur.execute(f"""
                SELECT m.{media_url_col}, m.page_url, COALESCE(mc.host,''), COALESCE(m.title,''),
                       COALESCE(m.{description_col},'')
                FROM judge_snapshot.{table} m
                LEFT JOIN judge_snapshot.media_crawl_pages mc ON mc.url=m.page_url
                WHERE (m.{media_url_col},m.page_url)>(%s,%s)
                  AND (m.{media_url_col},m.page_url)<=(%s,%s)
                ORDER BY m.{media_url_col},m.page_url
            """, (*cursor, *end_key))
            while True:
                rows = cur.fetchmany(args.batch_size)
                if not rows:
                    break
                operations = []
                for media_url, page_url, host, title, description in rows:
                    key = f"{kind[:-1]}\n{page_url}\n{media_url}"
                    operations.append((stable_id("media", key), media_fields(host, title, description)))
                if operations:
                    apply_batch(pool, args.vespa_url, operations, args.state_file, state,
                                kind, [rows[-1][0], rows[-1][1]])
            cur.close()

    progress = state.setdefault("lexical_repair", {})
    progress["complete"] = True
    progress["completed_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["build_fingerprint"] = FINGERPRINT
    save_state(args.state_file, state)
    print(json.dumps({
        "snapshot_id": state["snapshot_id"],
        "new_build_fingerprint": FINGERPRINT,
        "pages_updated": progress.get("pages_updated", 0),
        "images_updated": progress.get("images_updated", 0),
        "videos_updated": progress.get("videos_updated", 0),
        "embedding_vectors_modified": 0,
        "complete": True,
    }, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
