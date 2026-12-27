#!/usr/bin/env python3
"""Build a deterministic, local host-level PageRank projection from snapshot links.

The imported PostgreSQL snapshot remains read-only. SQLite is used as a disk-backed
workspace so the graph and iterative state do not have to fit in Python memory.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import time
from pathlib import Path

import psycopg

DAMPING = 0.85
MAX_ITERATIONS = 30
TOLERANCE = 1e-10
LOOKBACK_SECONDS = 15552000


def normalize_host(host: str | None) -> str:
    value = (host or "").strip().lower().rstrip(".")
    return value[4:] if value.startswith("www.") else value


def compute_pagerank(work_db: Path, edges, iterations=MAX_ITERATIONS,
                     damping=DAMPING, tolerance=TOLERANCE):
    """Persist edges and run deterministic PageRank using disk-backed SQLite."""
    if not 0.0 < damping < 1.0:
        raise ValueError("damping must be between zero and one")
    work_db.parent.mkdir(parents=True, exist_ok=True)
    if work_db.exists():
        work_db.unlink()
    db = sqlite3.connect(work_db)
    try:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-65536")
        db.executescript("""
            CREATE TABLE edges(source TEXT NOT NULL, target TEXT NOT NULL,
                               PRIMARY KEY(source,target)) WITHOUT ROWID;
            CREATE TABLE nodes(host TEXT PRIMARY KEY, rank REAL NOT NULL DEFAULT 0,
                               next_rank REAL NOT NULL DEFAULT 0,
                               outdegree INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
            CREATE TABLE contributions(target TEXT PRIMARY KEY, value REAL NOT NULL) WITHOUT ROWID;
        """)
        batch = []
        edge_count = 0
        for source, target in edges:
            source, target = normalize_host(source), normalize_host(target)
            if not source or not target or source == target:
                continue
            batch.append((source, target))
            if len(batch) >= 10000:
                db.executemany("INSERT OR IGNORE INTO edges VALUES (?,?)", batch)
                edge_count += len(batch)
                batch.clear()
        if batch:
            db.executemany("INSERT OR IGNORE INTO edges VALUES (?,?)", batch)
            edge_count += len(batch)
        db.executescript("""
            INSERT OR IGNORE INTO nodes(host)
              SELECT source FROM edges UNION SELECT target FROM edges;
            CREATE INDEX edges_target_idx ON edges(target);
            UPDATE nodes SET outdegree =
              (SELECT COUNT(*) FROM edges WHERE edges.source=nodes.host);
        """)
        node_count = db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        unique_edges = db.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        if node_count == 0 or unique_edges == 0:
            raise RuntimeError("host-link graph is empty; refusing to publish an index without PageRank")
        initial = 1.0 / node_count
        db.execute("UPDATE nodes SET rank=?", (initial,))
        converged_iteration = iterations
        for iteration in range(1, iterations + 1):
            db.execute("DELETE FROM contributions")
            db.execute("""
                INSERT INTO contributions(target,value)
                SELECT e.target, SUM(n.rank / n.outdegree)
                FROM edges e JOIN nodes n ON n.host=e.source
                WHERE n.outdegree > 0
                GROUP BY e.target
            """)
            dangling = db.execute(
                "SELECT COALESCE(SUM(rank),0) FROM nodes WHERE outdegree=0"
            ).fetchone()[0]
            base = (1.0 - damping + damping * dangling) / node_count
            db.execute("""
                UPDATE nodes SET next_rank =
                  ? + ? * COALESCE((SELECT value FROM contributions c
                                    WHERE c.target=nodes.host),0)
            """, (base, damping))
            delta = db.execute(
                "SELECT COALESCE(SUM(ABS(next_rank-rank)),0) FROM nodes"
            ).fetchone()[0]
            db.execute("UPDATE nodes SET rank=next_rank")
            db.commit()
            if delta <= tolerance:
                converged_iteration = iteration
                break
        maximum = db.execute("SELECT MAX(rank) FROM nodes").fetchone()[0] or 1.0
        scores = {
            host: min(1.0, max(0.0, rank / maximum))
            for host, rank in db.execute("SELECT host,rank FROM nodes")
        }
        return {
            "scores": scores,
            "node_count": node_count,
            "edge_count": unique_edges,
            "iterations": converged_iteration,
            "damping": damping,
            "tolerance": tolerance,
        }
    finally:
        db.close()


def source_edges(conn):
    """Yield recent edges from trusted/low-spam source hosts only."""
    cur = conn.cursor(name="pagerank_host_edges")
    cur.itersize = 50000
    cur.execute("""
        SELECT
          CASE WHEN left(hl.source,4)='www.' THEN substring(hl.source from 5) ELSE hl.source END,
          CASE WHEN left(hl.target,4)='www.' THEN substring(hl.target from 5) ELSE hl.target END
        FROM judge_snapshot.host_links hl
        WHERE hl.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - %s
          AND (
            EXISTS (SELECT 1 FROM judge_snapshot.trusted_hosts th
                    WHERE th.host IN (hl.source,
                      CASE WHEN left(hl.source,4)='www.' THEN substring(hl.source from 5)
                           ELSE 'www.' || hl.source END))
            OR EXISTS (SELECT 1 FROM judge_snapshot.site_ratings sr
                       WHERE sr.host=CASE WHEN left(hl.source,4)='www.'
                                          THEN substring(hl.source from 5) ELSE hl.source END
                         AND sr.spam < 25)
          )
          AND regexp_replace(lower(hl.source),
              '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
              ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
    """, (LOOKBACK_SECONDS,))
    try:
        while rows := cur.fetchmany(50000):
            yield from rows
    finally:
        cur.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default=os.environ.get("PAIDA_DATABASE_URL"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--work-db", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=MAX_ITERATIONS)
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or PAIDA_DATABASE_URL is required")
    if args.iterations < 1 or args.iterations > 100:
        parser.error("--iterations must be between 1 and 100")
    started = time.monotonic()
    with psycopg.connect(args.database_url) as conn:
        conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        snapshot = conn.execute("""
            SELECT snapshot_id FROM judge_snapshot.snapshot_imports
            WHERE import_status='complete' ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        if not snapshot:
            raise RuntimeError("no completed imported source dataset exists")
        result = compute_pagerank(args.work_db, source_edges(conn), iterations=args.iterations)
    result["snapshot_id"] = snapshot[0]
    try:
        args.work_db.unlink()
    except FileNotFoundError:
        pass
    scores = result.pop("scores")
    result.update({
        "algorithm": "host-pagerank-v1",
        "built_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "normalization": "score divided by maximum host PageRank; range [0,1]",
        "source_policy": "recent six-month links from trusted or low-spam hosts",
        "scores": scores,
    })
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                         encoding="utf-8")
    temporary.replace(args.output)
    print(json.dumps({k:v for k,v in result.items() if k != "scores"},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
