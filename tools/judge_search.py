#!/usr/bin/env python3
"""Parallel, snapshot-bound retrieval for the manual Paida2 Judge."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import threading
import time
from pathlib import Path

from judge_text import index_text

DIMENSION = 384
TOP = 10  # only the first ten results of each variant are judged and reported
CAP_POOL = 50  # the site cap needs a deeper hybrid_full list to still fill ten places
QUERY_WORKERS = 4  # one per core; more only makes summary reads time out
ATTEMPTS = 4
MAX_FAILED_SHARE = 0.02
EMBED_WORKERS = 4
EMBED_BATCH = 32
EXCERPT_WORKERS = 4
VESPA_VARIANTS = (
    "bm25_only",
    "bm25_pagerank",
    "hybrid_no_pagerank",
    "hybrid_full_no_pagerank",
    "hybrid_full_no_spam",
    "hybrid_full_no_quality",
    "hybrid_full_no_trust",
    "hybrid_full_no_authority",
    "hybrid_full",
)
SITE_CAP = 2
VARIANTS = VESPA_VARIANTS + ("hybrid_full_site_cap2",)
SIGNAL_FIELDS = (
    "pagerank", "spam_rank_factor", "quality", "page_spam", "site_spam", "site_quality",
    "site_trust", "site_distrust", "trusted", "inbound_sites", "authority",
)
# Never ask for body text or vectors: large summaries are what time out.
SUMMARY_FIELDS = ",".join(("url", "site_host", "title_display", "description_display")
                          + SIGNAL_FIELDS)
_thread_local = threading.local()


def load_queries(path: Path):
    category, rows, seen = "other", [], set()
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
            raise ValueError(f"{path}:{number}: expected one query per line")
        if line in seen:
            raise ValueError(f"{path}:{number}: duplicate query text")
        seen.add(line)
        rows.append({"category": category, "query": line})
    if not rows:
        raise ValueError("the Judge query file contains no queries")
    return rows


def session():
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    if not hasattr(_thread_local, "session"):
        retry = Retry(
            total=4, connect=4, read=4, status=4,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(("POST",)),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=QUERY_WORKERS + EMBED_WORKERS,
            pool_maxsize=QUERY_WORKERS + EMBED_WORKERS,
        )
        client = requests.Session()
        client.mount("http://", adapter)
        client.mount("https://", adapter)
        _thread_local.session = client
    return _thread_local.session


def embed_batch(endpoint, rows):
    response = session().post(
        f"{endpoint.rstrip('/')}/embed",
        json={"inputs": [f"query: {row['query']}" for row in rows]},
        timeout=180,
    )
    response.raise_for_status()
    vectors = response.json()
    if len(vectors) != len(rows) or any(len(v) != DIMENSION for v in vectors):
        raise RuntimeError("embedding batch returned an invalid shape")
    return vectors


def search_variant(endpoint, query, vector, variant):
    lexical = variant.startswith("bm25")
    yql = (
        f'select {SUMMARY_FIELDS} from paida where doc_type contains "page" AND userInput(@query)'
        if lexical else
        f'select {SUMMARY_FIELDS} from paida where doc_type contains "page" AND '
        '(userInput(@query) OR ({targetHits: 200}nearestNeighbor(embedding,q_embedding)))'
    )
    body = {
        "yql": yql,
        "query": index_text(query),
        "ranking": variant,
        "language": "fa",
        "hits": CAP_POOL if variant == "hybrid_full" else TOP,
        "offset": 0,
        # Vespa's 0.5 s default is meant for serving. An evaluation on a small
        # runner must wait for full results instead of failing or degrading.
        "timeout": "60s",
        "ranking.softtimeout.enable": False,
    }
    if not lexical:
        body["input.query(q_embedding)"] = vector
    for attempt in range(1, ATTEMPTS + 1):
        started = time.monotonic()
        try:
            response = session().post(f"{endpoint.rstrip('/')}/search/", json=body, timeout=180)
            response.raise_for_status()
            root = response.json().get("root", {})
            if root.get("errors"):
                raise RuntimeError(f"Vespa query error for {variant}: {root['errors']}")
            break
        except Exception:
            # A cold index times out on first reads and succeeds once pages are cached.
            if attempt == ATTEMPTS:
                raise
            time.sleep(5 * attempt)
    hits = []
    for child in root.get("children", [])[:TOP]:
        fields = child.get("fields", {})
        url = fields.get("url")
        if not url:
            continue
        hits.append({
            "url": url,
            "host": fields.get("site_host", ""),
            "title": fields.get("title_display", ""),
            "description": fields.get("description_display", ""),
            "vespa_score": float(child.get("relevance", 0.0)),
            "signals": {
                key: fields.get(key) for key in SIGNAL_FIELDS if key in fields
            },
        })
    return hits, (time.monotonic() - started) * 1000


def wait_until_searchable(endpoint, expected_pages, timeout_seconds=1800):
    """A restored index answers health checks long before all documents are loaded."""
    deadline = time.monotonic() + timeout_seconds
    previous, last = None, "no response"
    while time.monotonic() < deadline:
        try:
            root = session().post(f"{endpoint.rstrip('/')}/search/", json={
                "yql": 'select url from paida where doc_type contains "page"',
                "hits": 0, "timeout": "60s",
            }, timeout=90).json().get("root", {})
            count = root.get("fields", {}).get("totalCount", 0)
            full = root.get("coverage", {}).get("full", False)
            last = f"pages={count}, full_coverage={full}, errors={root.get('errors')}"
            if count > 0 and full and not root.get("errors") and count == previous:
                print(f"index is searchable: pages={count}, checkpoint recorded={expected_pages}",
                      flush=True)
                return
            previous = count
        except Exception as error:
            last = f"{type(error).__name__}: {error}"
        print(f"waiting for the restored index: {last}", flush=True)
        time.sleep(15)
    raise RuntimeError(f"restored index never became searchable: {last}")


def fetch_excerpts(database_url, urls):
    if not urls:
        return {}
    import psycopg
    import zstandard
    unique = list(dict.fromkeys(urls))
    batches = [unique[i:i + 1000] for i in range(0, len(unique), 1000)]

    def load_batch(batch):
        decompressor = zstandard.ZstdDecompressor()
        with psycopg.connect(database_url) as read_conn:
            read_conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            rows = read_conn.execute("""
                SELECT url,body_z FROM judge_snapshot.pages WHERE url = ANY(%s)
            """, (batch,)).fetchall()
        excerpts = {}
        for url, body_z in rows:
            text = ""
            if body_z:
                try:
                    with decompressor.stream_reader(io.BytesIO(bytes(body_z))) as reader:
                        text = reader.read(900).decode("utf-8", "replace")
                except Exception:
                    text = ""
            excerpts[url] = text
        return excerpts

    excerpts = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=EXCERPT_WORKERS) as pool:
        futures = {pool.submit(load_batch, batch): batch for batch in batches}
        completed = 0
        for future in concurrent.futures.as_completed(futures):
            excerpts.update(future.result())
            completed += len(futures[future])
            print(f"loaded excerpts for {completed}/{len(unique)} unique URLs", flush=True)
    return excerpts

def atomic_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                         encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--queries", type=Path, default=Path("queries/judge.tsv"))
    parser.add_argument("--output", type=Path, default=Path("report/results.json"))
    parser.add_argument("--snapshot-output", type=Path, default=Path("report/snapshot.json"))
    parser.add_argument("--checkpoint", type=Path, default=Path("report/retrieval-checkpoint.json"))
    parser.add_argument("--excerpt-cache", type=Path, default=Path("report/excerpts-cache.json"))
    parser.add_argument("--index-manifest", type=Path, required=True)
    parser.add_argument("--database-url", default=os.environ.get("JUDGE_DATABASE_URL"))
    parser.add_argument("--vespa-url", default=os.environ.get("PAIDA_VESPA_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--embedding-url", default=os.environ.get("PAIDA_EMBEDDING_URL", "http://127.0.0.1:8081"))
    parser.add_argument("--expected-snapshot-id", default=os.environ.get("EXPECTED_SNAPSHOT_ID", ""))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or JUDGE_DATABASE_URL is required")

    import psycopg
    queries = load_queries(args.queries)
    query_hash = hashlib.sha256(
        json.dumps(queries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    manifest_bytes = args.index_manifest.read_bytes()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    manifest = json.loads(manifest_bytes)
    missing_profiles = sorted(set(VESPA_VARIANTS) - set(manifest.get("ranking_profiles", [])))
    if manifest.get("judge_schema_version") != 2 or missing_profiles:
        raise RuntimeError(
            f"index bundle does not contain Judge schema v2 profiles: {missing_profiles}"
        )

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
        snapshot_id = str(snapshot[0])
        if args.expected_snapshot_id and snapshot_id != args.expected_snapshot_id:
            raise RuntimeError(
                f"selected index snapshot {args.expected_snapshot_id} does not match "
                f"the imported PostgreSQL snapshot {snapshot_id}"
            )

        state = {}
        if args.checkpoint.exists():
            try:
                state = json.loads(args.checkpoint.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
        compatible = (
            state.get("snapshot_id") == snapshot_id
            and state.get("query_hash") == query_hash
            and state.get("variants") == list(VARIANTS)
            and state.get("top_k") == TOP
            and state.get("index_manifest_sha256") == manifest_hash
        )
        results = state.get("results", {}) if compatible else {}
        print(
            f"snapshot={snapshot_id}; queries={len(queries)}; variants={len(VARIANTS)}; "
            f"top_k={TOP}; query_workers={QUERY_WORKERS}; embed_workers={EMBED_WORKERS}; "
            f"resume={len(results)}/{len(queries)}",
            flush=True,
        )

        missing_rows = [row for row in queries if row["query"] not in results]
        vectors = {}
        embedding_started = time.monotonic()
        embedding_seconds = 0.0
        retrieval_started = time.monotonic()
        retrieval_seconds = 0.0
        if missing_rows:
            wait_until_searchable(args.vespa_url, manifest.get("page_documents_fed"))
            chunks = [missing_rows[i:i + EMBED_BATCH]
                      for i in range(0, len(missing_rows), EMBED_BATCH)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=EMBED_WORKERS) as pool:
                futures = {pool.submit(embed_batch, args.embedding_url, chunk): chunk for chunk in chunks}
                for future in concurrent.futures.as_completed(futures):
                    chunk = futures[future]
                    for row, vector in zip(chunk, future.result()):
                        vectors[row["query"]] = vector
            embedding_seconds = time.monotonic() - embedding_started
            retrieval_started = time.monotonic()
            completed = 0
            failures = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=QUERY_WORKERS) as pool:
                futures = {
                    pool.submit(
                        retrieve_one, args.vespa_url, row, vectors[row["query"]]
                    ): row for row in missing_rows
                }
                for future in concurrent.futures.as_completed(futures):
                    row = futures[future]
                    try:
                        results[row["query"]] = future.result()
                    except Exception as exc:
                        failures.append({"query": row["query"], "error": str(exc)})
                    completed += 1
                    if completed % 10 == 0 or completed == len(missing_rows):
                        atomic_json(args.checkpoint, {
                            "snapshot_id": snapshot_id, "query_hash": query_hash,
                            "variants": list(VARIANTS), "top_k": TOP,
                            "index_manifest_sha256": manifest_hash,
                            "retrieval_complete": False, "results": results,
                            "failures": failures,
                        })
                        print(f"retrieved {completed}/{len(missing_rows)} missing queries",
                              flush=True)
            retrieval_seconds = time.monotonic() - retrieval_started
            if len(failures) > max(5, int(len(queries) * MAX_FAILED_SHARE)):
                raise RuntimeError(
                    f"{len(failures)} query retrievals failed; successful work checkpointed. "
                    + json.dumps(failures[:10], ensure_ascii=False)
                )

        skipped = [query["query"] for query in queries if query["query"] not in results]
        if len(skipped) == len(queries):
            raise RuntimeError("every query retrieval failed: " + json.dumps(failures[:5], ensure_ascii=False))
        if skipped:
            print(f"::warning::{len(skipped)} queries were left out after retries: "
                  + ", ".join(skipped[:10]), flush=True)
        rows = []
        for query in queries:
            if query["query"] not in results:
                continue
            item = results[query["query"]]
            rows.append({
                "category": query["category"], "query": query["query"],
                "variants": item["variants"],
                "retrieval_ms": item["retrieval_ms"],
            })

        all_urls = [
            hit["url"] for row in rows for variant in VARIANTS
            for hit in row["variants"][variant]["hits"]
        ]
        excerpt_started = time.monotonic()
        excerpts = {}
        if args.excerpt_cache.exists():
            try:
                excerpts = json.loads(args.excerpt_cache.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                excerpts = {}
        missing_excerpt_urls = [url for url in set(all_urls) if url not in excerpts]
        fetched_excerpts = fetch_excerpts(args.database_url, missing_excerpt_urls)
        excerpts.update(fetched_excerpts)
        excerpt_seconds = time.monotonic() - excerpt_started
        atomic_json(args.excerpt_cache, excerpts)
        snapshot_data = {
            "snapshot_id": snapshot_id,
            "evaluation_scope": os.environ.get("JUDGE_EVALUATION_SCOPE", "complete_index"),
            "source_artifacts": snapshot[1],
            "row_counts": snapshot[2],
            "source_summary": snapshot[3],
            "completed_at": snapshot[4].isoformat() if snapshot[4] else None,
            "query_count": len(rows),
            "skipped_queries": skipped,
            "variants": list(VARIANTS),
            "index_manifest_sha256": manifest_hash,
            "index_build_fingerprint": manifest.get("index_build_fingerprint"),
            "judge_schema_version": manifest.get("judge_schema_version"),
            "retrieval_depth_per_variant": TOP,
            "candidate_hit_count": len(all_urls),
            "unique_candidate_urls": len(set(all_urls)),
            "resumed_query_count": len(queries) - len(missing_rows),
            "excerpt_count": len(excerpts),
            "excerpt_cache_reused_count": len(set(all_urls)) - len(missing_excerpt_urls),
            "stage_timings_seconds": {
                "embedding": round(embedding_seconds, 2),
                "parallel_retrieval": round(retrieval_seconds, 2),
                "excerpt_fetch_and_decode": round(excerpt_seconds, 2),
            },
            "retrieval_engine": "Vespa BM25 and HNSW; same snapshot and query set",
            "embedding_model": "intfloat/multilingual-e5-small",
            "automatic_relevance_judge": "BAAI/bge-reranker-v2-m3",
            "human_labels": False,
            "parallelism": {
                "query_workers": QUERY_WORKERS,
                "embedding_workers": EMBED_WORKERS,
                "embedding_batch_size": EMBED_BATCH,
                "excerpt_workers": EXCERPT_WORKERS,
            },
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    args.snapshot_output.parent.mkdir(parents=True, exist_ok=True)
    args.snapshot_output.write_text(json.dumps(snapshot_data, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    excerpt_output = args.output.with_name("excerpts.json")
    excerpt_output.write_text(json.dumps(excerpts, ensure_ascii=False, separators=(",", ":")),
                              encoding="utf-8")
    atomic_json(args.checkpoint, {
        "snapshot_id": snapshot_id, "query_hash": query_hash,
        "variants": list(VARIANTS), "top_k": TOP,
        "index_manifest_sha256": manifest_hash,
        "retrieval_complete": not skipped, "results": results, "failures": [],
    })
    total = sum(len(row["variants"][name]["hits"]) for row in rows for name in VARIANTS)
    print(f"saved {len(rows)} queries, {total} result candidates, snapshot={snapshot_id}")


def retrieve_one(vespa_url, row, vector):
    started = time.monotonic()
    variants = {}
    for variant in VESPA_VARIANTS:
        hits, elapsed = search_variant(vespa_url, row["query"], vector, variant)
        variants[variant] = {"hits": hits, "retrieval_ms": round(elapsed, 2)}
    diverse, host_counts = [], {}
    for hit in variants["hybrid_full"]["hits"]:
        host = (hit.get("host") or "").lower().removeprefix("www.")
        if len(diverse) == TOP:
            break
        if host_counts.get(host, 0) >= SITE_CAP:
            continue
        host_counts[host] = host_counts.get(host, 0) + 1
        diverse.append(hit)
    variants["hybrid_full_site_cap2"] = {
        "hits": diverse,
        "retrieval_ms": variants["hybrid_full"]["retrieval_ms"],
        "postprocess": {"per_host_limit": SITE_CAP, "source_variant": "hybrid_full"},
    }
    variants["hybrid_full"]["hits"] = variants["hybrid_full"]["hits"][:TOP]
    return {"variants": variants, "retrieval_ms": round((time.monotonic() - started) * 1000, 2)}


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if os.environ.get("GITHUB_ACTIONS"):
            # Publish the reason as an annotation, readable through the API.
            text = f"{type(error).__name__}: {error}"[:3000]
            text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::error title=Judge retrieval::{text}", flush=True)
        raise
