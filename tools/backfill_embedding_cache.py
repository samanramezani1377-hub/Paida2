#!/usr/bin/env python3
"""Fill the embedding cache from vectors already stored in a Vespa index.

Nothing is re-embedded: each indexed document's vector is read back from Vespa and
stored under the hash of the input the builder used for it. A sample is then
re-embedded to prove that keys and vectors belong together.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from pathlib import Path

import psycopg
import requests
import zstandard

from build_main_search_index import DIMENSION, decode_body, stable_id
from embedding_cache import EmbeddingCache, input_hash


def source_documents(conn):
    """Yield (document id, TEI input) exactly as build_main_search_index.py makes them."""
    decompressor = zstandard.ZstdDecompressor()
    with conn.cursor(name="backfill_pages") as cur:
        cur.itersize = 500
        cur.execute("SELECT url,title,description,body_z FROM judge_snapshot.pages "
                    "WHERE body_z IS NOT NULL AND octet_length(body_z)>0")
        for url, title, description, body_z in cur:
            body = decode_body(body_z, decompressor)
            yield stable_id("page", url), f"passage: {title or ''}\n{description or ''}\n{body[:1200]}"
    for kind, query in (
        ("image", "SELECT image_url,page_url,title,alt FROM judge_snapshot.media_images"),
        ("video", "SELECT video_url,page_url,title,description FROM judge_snapshot.media_videos"),
    ):
        with conn.cursor(name=f"backfill_{kind}") as cur:
            cur.itersize = 2000
            cur.execute(query)
            for media_url, page_url, title, description in cur:
                docid = stable_id("media", f"{kind}\n{page_url}\n{media_url}")
                yield docid, f"passage: {title or ''}\n{description or ''}\n{page_url}"


def visit(vespa_url):
    session = requests.Session()
    params = {"wantedDocumentCount": 1024, "fieldSet": "paida:embedding", "timeout": "180s"}
    while True:
        response = session.get(f"{vespa_url.rstrip('/')}/document/v1/paida/paida/docid",
                               params=params, timeout=240)
        response.raise_for_status()
        payload = response.json()
        for document in payload.get("documents", []):
            tensor = document.get("fields", {}).get("embedding")
            values = tensor.get("values") if isinstance(tensor, dict) else tensor
            if values is not None:
                yield document["id"].rsplit(":", 1)[-1], values
        if not payload.get("continuation"):
            return
        params["continuation"] = payload["continuation"]


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--vespa-url", default="http://127.0.0.1:8080")
    parser.add_argument("--embedding-url", default="http://127.0.0.1:8081")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    args = parser.parse_args()
    args.cache.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as work:
        keys = sqlite3.connect(str(Path(work) / "keys.sqlite"))
        keys.execute("CREATE TABLE doc(id TEXT PRIMARY KEY, key BLOB NOT NULL) WITHOUT ROWID")
        keys.execute("CREATE TABLE sample(key BLOB PRIMARY KEY, input TEXT NOT NULL)")
        with psycopg.connect(args.database_url) as conn:
            for number, (docid, text) in enumerate(source_documents(conn), 1):
                key = input_hash(text)
                keys.execute("INSERT OR IGNORE INTO doc VALUES (?,?)", (docid, key))
                if key[0] == 0:  # a deterministic 1/256 sample for verification
                    keys.execute("INSERT OR IGNORE INTO sample VALUES (?,?)", (key, text))
                if number % 100_000 == 0:
                    keys.commit()
                    print(f"Hashed {number:,} source documents.", flush=True)
        keys.commit()

        cache = EmbeddingCache(args.cache)
        batch, found, seen = [], 0, 0
        for docid, values in visit(args.vespa_url):
            seen += 1
            row = keys.execute("SELECT key FROM doc WHERE id=?", (docid,)).fetchone()
            if not row:
                continue
            if len(values) != DIMENSION:
                raise RuntimeError("Vespa returned a vector of the wrong size")
            batch.append((row[0], values))
            found += 1
            if len(batch) >= 1000:
                cache.put_many(batch)
                batch = []
            if found % 100_000 == 0:
                print(f"Cached {found:,} vectors.", flush=True)
        cache.put_many(batch)

        state = json.loads(args.state_file.read_text(encoding="utf-8"))
        expected = sum(int(state.get(f"{kind}_processed", 0)) for kind in ("pages", "images", "videos"))
        print(f"Vespa documents={seen:,} matched={found:,} confirmed_by_checkpoint={expected:,} "
              f"distinct_inputs={len(cache):,}", flush=True)
        if found == 0 or found < expected * 0.999:
            raise RuntimeError("the index did not yield all documents confirmed by its checkpoint")

        checked = 0
        for key, text in keys.execute("SELECT key,input FROM sample"):
            stored = cache.get_many([key]).get(key)
            if stored is None:
                continue  # not indexed yet; the builder will compute it
            response = requests.post(f"{args.embedding_url.rstrip('/')}/embed",
                                     json={"inputs": [text], "truncate": True}, timeout=180)
            response.raise_for_status()
            similarity = cosine(stored, response.json()[0])
            if similarity < 0.999:
                raise RuntimeError(f"cached vector does not match its input (cosine={similarity:.5f})")
            checked += 1
            if checked == 64:
                break
        if checked == 0 and found >= 5000:
            raise RuntimeError("no sample was available to verify the cache")
        print(f"Verified {checked} sampled vectors against TEI.", flush=True)
        cache.close()
        keys.close()


if __name__ == "__main__":
    main()
