#!/usr/bin/env python3
"""Build/resume Paida2's primary Vespa search index from the imported source dataset. The resulting schema and documents are compatible with the live Paida2 SearchIndex.

Every batch is checkpointed after all its Vespa puts succeed. Replaying a batch is
safe because document IDs are stable and document puts replace the same record.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

import psycopg
import requests
import zstandard

from judge_text import index_text

DIMENSION = 384
BATCH_SIZE = 32
FEED_WORKERS = 24


def stable_id(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}\0{value}".encode("utf-8")).hexdigest()


def read_state(path: Path, snapshot_id: str) -> dict:
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("snapshot_id") != snapshot_id:
            raise RuntimeError(
                f"index checkpoint belongs to snapshot {state.get('snapshot_id')}, "
                f"not {snapshot_id}; use a fresh state file"
            )
        return state
    return {
        "snapshot_id": snapshot_id,
        "pages_last_url": "",
        "pages_processed": 0,
        "images_last_key": ["", ""],
        "images_processed": 0,
        "videos_last_key": ["", ""],
        "videos_processed": 0,
    }


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(path)


def decode_body(blob, decompressor):
    if not blob:
        return ""
    raw = decompressor.decompress(bytes(blob), max_output_size=64 * 1024 * 1024)
    return raw.decode("utf-8", "replace")


def embed_batch(session, endpoint, texts):
    response = session.post(
        f"{endpoint.rstrip('/')}/embed",
        json={"inputs": [f"passage: {text}" for text in texts]},
        timeout=180,
    )
    response.raise_for_status()
    vectors = response.json()
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise RuntimeError("embedding service returned a wrong number of vectors")
    for vector in vectors:
        if len(vector) != DIMENSION or any(not math.isfinite(float(x)) for x in vector):
            raise RuntimeError("embedding service returned an invalid 384-dimensional vector")
    return vectors


def feed_one(vespa_url, doc_id, document):
    response = requests.put(
        f"{vespa_url.rstrip('/')}/document/v1/paida/paida/docid/{doc_id}",
        json=document,
        timeout=180,
    )
    response.raise_for_status()


def page_document(row, body, embedding):
    (
        url, host, title, description, _body_z, published_at, fetched_at,
        quality, spam, simhash, authority,
    ) = row
    title = title or ""
    description = description or ""
    fields = {
        "doc_type": "page",
        "url": url,
        "host": host or (urlparse(url).hostname or ""),
        "title": index_text(title),
        "title_display": title,
        "description": index_text(description),
        "description_display": description,
        "body": index_text(body[:100_000]),
        "language": "fa" if any("\u0600" <= ch <= "\u06ff" for ch in body[:2000]) else "und",
        "fetched_at": int(fetched_at or 0),
        "quality": max(0.0, min(1.0, float(quality or 0) / 100.0)),
        "spam_risk": max(0.0, min(1.0, float(spam or 0) / 100.0)),
        "authority": max(0.0, min(1.0, float(authority or 0.0))),
        "active": True,
        "embedding": {"values": embedding},
    }
    if published_at is not None and int(published_at) > 0:
        fields["published_at"] = int(published_at)
    if simhash is not None:
        fields["duplicate_fingerprint"] = int(simhash)
    return {"fields": fields}


def media_document(kind, media_url, page_url, host, title, description,
                   thumbnail_url, width, height, duration, embedding):
    title = title or ""
    description = description or ""
    fields = {
        "doc_type": "media",
        "url": media_url,
        "host": host or (urlparse(page_url).hostname or ""),
        "title": index_text(title),
        "title_display": title,
        "description": index_text(description),
        "description_display": description,
        "body": "",
        "language": "fa" if any("\u0600" <= ch <= "\u06ff" for ch in title + description) else "und",
        "page_url": page_url,
        "media_type": kind,
        "active": True,
        "quality": 0.0,
        "spam_risk": 0.0,
        "authority": 0.0,
        "embedding": {"values": embedding},
    }
    if width is not None:
        fields["width"] = int(width)
    if height is not None:
        fields["height"] = int(height)
    if thumbnail_url:
        fields["thumbnail_url"] = thumbnail_url
    if duration:
        fields["duration"] = str(duration)
    return {"fields": fields}


def run_pages(conn, session, vespa_url, embedding_url, state_path, state, decompressor):
    last_url = state.get("pages_last_url", "")
    processed = int(state.get("pages_processed", 0))
    cur = conn.cursor(name="main_source_pages")
    cur.itersize = BATCH_SIZE
    cur.execute("""
        SELECT p.url,p.host,p.title,p.description,p.body_z,p.published_at,p.fetched_at,
               p.quality_score,p.spam_score,p.simhash,COALESCE(r.trust,0.0)
        FROM judge_snapshot.pages p
        LEFT JOIN judge_snapshot.site_ratings r ON r.host=p.host
        WHERE p.body_z IS NOT NULL AND octet_length(p.body_z)>0 AND p.url>%s
        ORDER BY p.url
    """, (last_url,))
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=FEED_WORKERS) as pool:
        while True:
            rows = cur.fetchmany(BATCH_SIZE)
            if not rows:
                break
            bodies = [decode_body(row[4], decompressor) for row in rows]
            # Embeddings intentionally use a compact leading passage; BM25 still indexes
            # the full stored body. This keeps the two-million-page build tractable.
            texts = [
                f"{(row[2] or '')}\n{(row[3] or '')}\n{body[:1200]}"
                for row, body in zip(rows, bodies)
            ]
            vectors = embed_batch(session, embedding_url, texts)
            futures = []
            for row, body, vector in zip(rows, bodies, vectors):
                if not body.strip() and not (row[2] or "").strip():
                    continue
                doc = page_document(row, body, vector)
                futures.append(pool.submit(
                    feed_one, vespa_url, stable_id("page", row[0]), doc
                ))
            for future in as_completed(futures):
                future.result()
            processed += len(futures)
            last_url = rows[-1][0]
            state["pages_last_url"] = last_url
            state["pages_processed"] = processed
            write_state(state_path, state)
            if processed and processed % 5000 < BATCH_SIZE:
                elapsed = max(time.monotonic() - started, 0.001)
                print(
                    f"Vespa page feed: {processed:,} cumulative documents "
                    f"({processed/elapsed:.1f} docs/s this run)",
                    flush=True,
                )
    cur.close()
    return processed


def run_media_kind(conn, session, vespa_url, embedding_url, kind,
                   query, state_path, state, decompressor):
    key_name = f"{kind}s_last_key"
    count_name = f"{kind}s_processed"
    last_key = state.get(key_name, ["", ""])
    processed = int(state.get(count_name, 0))
    cur = conn.cursor(name=f"main_source_media_{kind}")
    cur.itersize = BATCH_SIZE
    cur.execute(query, (last_key[0], last_key[1]))
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=FEED_WORKERS) as pool:
        while True:
            rows = cur.fetchmany(BATCH_SIZE)
            if not rows:
                break
            texts = [
                f"{row[3] or ''}\n{row[4] or ''}\n{row[1]}"
                for row in rows
            ]
            vectors = embed_batch(session, embedding_url, texts)
            futures = []
            for row, vector in zip(rows, vectors):
                doc = media_document(
                    kind, row[0], row[1], row[2], row[3], row[4],
                    row[5], row[6], row[7], row[8], vector
                )
                media_key = f"{kind}\n{row[1]}\n{row[0]}"
                futures.append(pool.submit(
                    feed_one, vespa_url, stable_id("media", media_key), doc
                ))
            for future in as_completed(futures):
                future.result()
            processed += len(futures)
            last_key = [rows[-1][0], rows[-1][1]]
            state[key_name] = last_key
            state[count_name] = processed
            write_state(state_path, state)
            if processed and processed % 5000 < BATCH_SIZE:
                elapsed = max(time.monotonic() - started, 0.001)
                print(
                    f"Vespa {kind} feed: {processed:,} cumulative documents "
                    f"({processed/elapsed:.1f} docs/s this run)",
                    flush=True,
                )
    cur.close()
    return processed


def run_media(conn, session, vespa_url, embedding_url, state_path, state):
    image_query = """
        SELECT i.image_url,i.page_url,COALESCE(p.host,''),i.title,i.alt,
               '',i.width,i.height,''
        FROM judge_snapshot.media_images i
        LEFT JOIN judge_snapshot.media_crawl_pages p ON p.url=i.page_url
        WHERE (i.image_url,i.page_url)>(%s,%s)
        ORDER BY i.image_url,i.page_url
    """
    video_query = """
        SELECT v.video_url,v.page_url,COALESCE(p.host,''),v.title,v.description,
               v.thumbnail_url,NULL,NULL,v.duration
        FROM judge_snapshot.media_videos v
        LEFT JOIN judge_snapshot.media_crawl_pages p ON p.url=v.page_url
        WHERE (v.video_url,v.page_url)>(%s,%s)
        ORDER BY v.video_url,v.page_url
    """
    images = run_media_kind(
        conn, session, vespa_url, embedding_url, "image",
        image_query, state_path, state, None,
    )
    videos = run_media_kind(
        conn, session, vespa_url, embedding_url, "video",
        video_query, state_path, state, None,
    )
    return images, videos


def vespa_count(session, vespa_url, doc_type):
    response = session.post(
        f"{vespa_url.rstrip('/')}/search/",
        json={
            "yql": f'select url from paida where doc_type contains "{doc_type}"',
            "hits": 1,
            "ranking": "default",
        },
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    return int(payload.get("root", {}).get("fields", {}).get("totalCount", 0))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default=os.environ.get("PAIDA_DATABASE_URL"))
    parser.add_argument("--vespa-url", default=os.environ.get("PAIDA_VESPA_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--embedding-url", default=os.environ.get("PAIDA_EMBEDDING_URL", "http://127.0.0.1:8081"))
    parser.add_argument("--output", type=Path, default=Path("index-manifest.json"))
    parser.add_argument("--state-file", type=Path, default=Path("index-state.json"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or PAIDA_DATABASE_URL is required")

    session = requests.Session()
    for endpoint in (f"{args.vespa_url.rstrip('/')}/state/v1/health",
                     f"{args.embedding_url.rstrip('/')}/health"):
        response = session.get(endpoint, timeout=30)
        response.raise_for_status()

    with psycopg.connect(args.database_url) as conn:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        snapshot = conn.execute("""
            SELECT snapshot_id,source_artifacts,row_counts,source_summary
            FROM judge_snapshot.snapshot_imports
            WHERE import_status='complete'
            ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        if not snapshot:
            raise RuntimeError("no completed imported source dataset exists")

        state = read_state(args.state_file, snapshot[0])
        decompressor = zstandard.ZstdDecompressor()
        pages = run_pages(
            conn, session, args.vespa_url, args.embedding_url,
            args.state_file, state, decompressor,
        )
        images, videos = run_media(
            conn, session, args.vespa_url, args.embedding_url,
            args.state_file, state,
        )
        manifest = {
            "snapshot_id": snapshot[0],
            "index_kind": "paida2-main-search",
            "index_format_version": 1,
            "built_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "page_documents_fed": pages,
            "image_documents_fed": images,
            "video_documents_fed": videos,
            "media_documents_fed": images + videos,
            "vespa_page_count": vespa_count(session, args.vespa_url, "page"),
            "vespa_media_count": vespa_count(session, args.vespa_url, "media"),
            "vespa_image": "vespaengine/vespa:8.763.13",
            "embedding_model": "intfloat/multilingual-e5-small",
            "embedding_dimension": DIMENSION,
        }
        if manifest["vespa_page_count"] < pages:
            raise RuntimeError("Vespa page document count is smaller than the successful feed count")
        if manifest["vespa_media_count"] < images + videos:
            raise RuntimeError("Vespa media document count is smaller than the successful feed count")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
