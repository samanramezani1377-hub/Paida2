#!/usr/bin/env python3
"""Generate content passages for the manual semantic Judge using Vespa only.

The query file contains category labels and Persian queries only. It deliberately
has no accepted-domain column or URL matching; relevance is judged by BGE CrossEncoder.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

from judge_text import index_text

DIMENSION = 384
TOP = 5


def load_queries(path: Path):
    category = "other"
    rows = []
    seen = set()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# category:"):
            category = line.split(":", 1)[1].strip()
            continue
        if line.startswith("#"):
            continue
        if "\t" in line:
            raise ValueError(
                f"{path}:{number}: expected one query per line; domain/rank columns are not accepted"
            )
        if line in seen:
            raise ValueError(f"{path}:{number}: duplicate query text")
        seen.add(line)
        rows.append({"category": category, "query": line})
    if not rows:
        raise ValueError("the Judge query file contains no queries")
    return rows


def embed_query(session, endpoint, query):
    response = session.post(
        f"{endpoint.rstrip('/')}/embed",
        json={"inputs": [f"query: {query}"]},
        timeout=120,
    )
    response.raise_for_status()
    vectors = response.json()
    if len(vectors) != 1 or len(vectors[0]) != DIMENSION:
        raise RuntimeError("query embedding response has an invalid shape")
    return vectors[0]


def fetch_excerpts(conn, urls):
    if not urls:
        return {}
    rows = conn.execute("""
        SELECT url,title,description,body_z
        FROM judge_snapshot.pages
        WHERE url = ANY(%s)
    """, (urls,)).fetchall()
    import zstandard
    decompressor = zstandard.ZstdDecompressor()
    excerpts = {}
    for url, title, description, body_z in rows:
        text = ""
        if body_z:
            text = decompressor.decompress(bytes(body_z), max_output_size=64 * 1024 * 1024).decode(
                "utf-8", "replace"
            )
        excerpts[url] = text[:700]
    return excerpts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--queries", type=Path, default=Path("queries/judge.tsv"))
    parser.add_argument("--output", type=Path, default=Path("report/results.json"))
    parser.add_argument("--snapshot-output", type=Path, default=Path("report/snapshot.json"))
    parser.add_argument("--database-url", default=os.environ.get("JUDGE_DATABASE_URL"))
    parser.add_argument("--vespa-url", default=os.environ.get("PAIDA_VESPA_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--embedding-url", default=os.environ.get("PAIDA_EMBEDDING_URL", "http://127.0.0.1:8081"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or JUDGE_DATABASE_URL is required")

    import psycopg
    import requests
    queries = load_queries(args.queries)
    session = requests.Session()
    results = []
    with psycopg.connect(args.database_url) as conn:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        snapshot = conn.execute("""
            SELECT snapshot_id,source_artifacts,row_counts,source_summary,completed_at
            FROM judge_snapshot.snapshot_imports
            WHERE import_status='complete'
            ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        if not snapshot:
            raise RuntimeError("Judge requires a completed, imported PostgreSQL snapshot")
        for index, row in enumerate(queries, 1):
            started = time.monotonic()
            vector = embed_query(session, args.embedding_url, row["query"])
            request = {
                "yql": (
                    'select * from paida where doc_type contains "page" AND '
                    '(userInput(@query) OR ({targetHits: 200}nearestNeighbor(embedding,q_embedding)))'
                ),
                "query": index_text(row["query"]),
                "input.query(q_embedding)": vector,
                "ranking": "hybrid",
                "language": "fa",
                "hits": TOP,
                "offset": 0,
            }
            response = session.post(
                f"{args.vespa_url.rstrip('/')}/search/",
                json=request,
                timeout=120,
            )
            response.raise_for_status()
            payload = response.json()
            children = payload.get("root", {}).get("children", [])
            hits = []
            for child in children[:TOP]:
                fields = child.get("fields", {})
                url = fields.get("url")
                if not url:
                    continue
                hits.append({
                    "url": url,
                    "host": fields.get("host", ""),
                    "title": fields.get("title_display", ""),
                    "description": fields.get("description_display", ""),
                    "score": float(child.get("relevance", 0.0)),
                })
            excerpts = fetch_excerpts(conn, [hit["url"] for hit in hits])
            for hit in hits:
                hit["excerpt"] = excerpts.get(hit["url"], "")
            results.append({
                "category": row["category"],
                "query": row["query"],
                "hits": hits,
                "retrieval_ms": round((time.monotonic() - started) * 1000, 2),
            })
            if index % 20 == 0 or index == len(queries):
                print(f"retrieved {index}/{len(queries)} queries", flush=True)

        snapshot_data = {
            "snapshot_id": snapshot[0],
            "source_artifacts": snapshot[1],
            "row_counts": snapshot[2],
            "source_summary": snapshot[3],
            "completed_at": snapshot[4].isoformat() if snapshot[4] else None,
            "query_count": len(queries),
            "retrieval_engine": "Vespa hybrid BM25 + HNSW",
            "embedding_model": "intfloat/multilingual-e5-small",
            "reranker_model": "BAAI/bge-reranker-v2-m3",
            "top_results_per_query": TOP,
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    args.snapshot_output.parent.mkdir(parents=True, exist_ok=True)
    args.snapshot_output.write_text(json.dumps(snapshot_data, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    print(f"saved {len(results)} judged-query inputs to {args.output}")
    print(f"snapshot: {snapshot_data['snapshot_id']}")


if __name__ == "__main__":
    main()
