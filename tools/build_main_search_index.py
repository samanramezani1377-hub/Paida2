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

from judge_text import index_stem_text, surface_text

DIMENSION = 384
BATCH_SIZE = 32
FEED_WORKERS = 24

# Mirrors Paida 1 src/spam.rs and src/store.rs ranking signals.
SPAM_HOST_MARKS = ("backlink", "1xbet", "xborobet", "shartbandi", "onlinecasino",
                   "viagra", "cialis", "levitra", "baclofen", "cymbalta", "tramadol",
                   "canadianpharm", "withoutdoctor", "withoutprescription")
SPAM_HOST_INNOCENT = ("specialis", "socialis", "commercialis", "officialis",
                      "financialis", "artificialis", "racialis", "provincialis")


def is_spam_host(host):
    value = (host or "").lower()
    for innocent in SPAM_HOST_INNOCENT:
        value = value.replace(innocent, " ")
    return any(mark in value for mark in SPAM_HOST_MARKS)


def _unit_percent(value, default=50.0):
    try:
        number = float(default if value is None else value)
    except (TypeError, ValueError):
        number = float(default)
    if not math.isfinite(number):
        number = float(default)
    return min(1.0, max(0.0, number / 100.0))


def legacy_spam_rank_factor(host, page_spam, site_spam, page_quality,
                            site_quality, trusted=False):
    effective_page_spam = 95.0 if page_spam is None and is_spam_host(host) else (page_spam or 0.0)
    effective_site_spam = 0.0 if trusted else (site_spam or 0.0)
    spam = (1.0 - 0.9 * _unit_percent(effective_page_spam, 0.0) ** 2) * (
        1.0 - 0.5 * _unit_percent(effective_site_spam, 0.0)
    )
    quality = 1.0 + 0.2 * (_unit_percent(page_quality) - 0.5) + 0.2 * (
        _unit_percent(site_quality) - 0.5
    )
    return max(0.0, spam * quality)


def legacy_authority_multiplier(inbound_sites):
    return min(1.0 + 0.15 * math.log1p(max(0, int(inbound_sites or 0))), 1.6)


def ranking_fields(host, page_spam, page_quality, site_spam, site_quality,
                   site_trust, site_distrust, site_copied, site_pages,
                   trusted, availability, checked_at, spam_signals, inbound_sites):
    authority = legacy_authority_multiplier(inbound_sites)
    return {
        "page_spam": float(page_spam or 0.0) / 100.0,
        "page_spam_scored": page_spam is not None,
        "site_spam": float(site_spam or 0.0) / 100.0,
        "site_quality": _unit_percent(site_quality),
        "site_trust": float(site_trust or 0.0),
        "site_distrust": float(site_distrust or 0.0),
        "site_copied": float(site_copied or 0.0),
        "site_pages": int(site_pages or 0),
        "trusted": bool(trusted),
        "availability": availability or "unchecked",
        "availability_checked_at": int(checked_at or 0),
        "inbound_sites": int(inbound_sites or 0),
        "authority": min(1.0, max(0.0, (authority - 1.0) / 0.6)),
        "authority_multiplier": authority,
        "spam_rank_factor": legacy_spam_rank_factor(
            host, page_spam, site_spam, page_quality, site_quality, trusted
        ),
        "spam_signals": list(bytes.fromhex(spam_signals)) if spam_signals else [],
    }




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
        quality, spam, simhash, site_trust, site_spam, site_quality,
        site_distrust, site_copied, site_pages, trusted, availability,
        availability_checked_at, spam_signals, inbound_sites, anchor_text,
        spam_score_version, spam_signals_version,
    ) = row
    title, description = title or "", description or ""
    host = host or (urlparse(url).hostname or "")
    fields = {
        "doc_type": "page", "url": url, "host": host,
        "domain": index_stem_text(host.replace(".", " ")),
        "domain_surface": surface_text(host.replace(".", " ")),
        "domain_exact": host.removeprefix("www.").lower(),
        "title": index_stem_text(title), "title_surface": surface_text(title), "title_display": title,
        "description": index_stem_text(description),
        "description_surface": surface_text(description), "description_display": description,
        "body": index_stem_text(body[:100_000]),
        "body_surface": surface_text(body[:100_000]),
        "body_preview": body[:5_000],
        "anchor": index_stem_text(anchor_text or ""),
        "anchor_surface": surface_text(anchor_text or ""),
        "language": "fa" if any("\\u0600" <= ch <= "\\u06ff" for ch in body[:2000]) else "und",
        "fetched_at": int(fetched_at or 0),
        "quality": max(0.0, min(1.0, float(50.0 if quality is None else quality) / 100.0)),
        "spam_risk": max(0.0, min(1.0, float(spam or 0) / 100.0)),
        "spam_score_version": int(spam_score_version or 0),
        "spam_signals_version": int(spam_signals_version or 0),
        "active": True, "embedding": {"values": embedding},
    }
    fields.update(ranking_fields(
        host, spam, quality, site_spam, site_quality, site_trust, site_distrust,
        site_copied, site_pages, trusted, availability, availability_checked_at,
        spam_signals, inbound_sites,
    ))
    if published_at is not None and int(published_at) > 0:
        fields["published_at"] = int(published_at)
    if simhash is not None:
        fields["duplicate_fingerprint"] = int(simhash)
    return {"fields": fields}


def run_pages(conn, session, vespa_url, embedding_url, state_path, state, decompressor):
    last_url = state.get("pages_last_url", "")
    processed = int(state.get("pages_processed", 0))
    cur = conn.cursor(name="main_source_pages")
    cur.itersize = BATCH_SIZE
    cur.execute("""
        SELECT p.url,p.host,p.title,p.description,p.body_z,p.published_at,p.fetched_at,
               p.quality_score,p.spam_score,p.simhash,
               COALESCE(r.trust,0.0),COALESCE(r.spam,0.0),COALESCE(r.quality,50.0),
               COALESCE(r.distrust,0.0),COALESCE(r.copied,0.0),COALESCE(r.pages,0),
               EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th
                      WHERE th.host IN (p.host,
                        CASE WHEN p.host LIKE 'www.%' THEN substring(p.host from 5)
                             ELSE 'www.' || p.host END)),
               COALESCE(h.availability,'unchecked'),h.checked_at,encode(p.signals,'hex'),
               (SELECT COUNT(DISTINCT hl.source) FROM judge_snapshot.host_links hl
                WHERE hl.target IN (p.host,
                    CASE WHEN p.host LIKE 'www.%' THEN substring(p.host from 5)
                         ELSE 'www.' || p.host END)
                  AND hl.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
                  AND (EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=hl.source)
                       OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr
                                 WHERE sr.host=hl.source AND sr.spam < 25))
                  AND regexp_replace(lower(hl.source), '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)', ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'),
               COALESCE((SELECT string_agg(a.anchor_text,' ')
                         FROM (SELECT DISTINCT ao.anchor_text
                               FROM judge_snapshot.anchor_observations ao
                               WHERE ao.target=p.url
                                 AND ao.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
                                 AND (EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=ao.source)
                                      OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr
                                                WHERE sr.host=ao.source AND sr.spam < 25))
                                 AND regexp_replace(lower(ao.source), '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)', ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
                               ORDER BY ao.anchor_text LIMIT 20) a),''),
               p.score_version,p.signals_version
        FROM judge_snapshot.pages p
        LEFT JOIN judge_snapshot.site_ratings r
          ON r.host=CASE WHEN p.host LIKE 'www.%' THEN substring(p.host from 5) ELSE p.host END
        LEFT JOIN judge_snapshot.hosts h
          ON h.host=CASE WHEN p.host LIKE 'www.%' THEN substring(p.host from 5) ELSE p.host END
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


def media_document(kind, media_url, page_url, host, title, description,
                   thumbnail_url, width, height, duration, embedding, ranking):
    title, description = title or "", description or ""
    host = host or (urlparse(page_url).hostname or "")
    (page_spam, page_quality, site_spam, site_quality, site_trust,
     site_distrust, site_copied, site_pages, trusted, availability,
     checked_at, spam_signals, inbound_sites) = ranking
    fields = {
        "doc_type": "media", "url": media_url, "host": host,
        "domain": index_stem_text(host.replace(".", " ")),
        "domain_surface": surface_text(host.replace(".", " ")),
        "domain_exact": host.removeprefix("www.").lower(),
        "title": index_stem_text(title), "title_surface": surface_text(title), "title_display": title,
        "description": index_stem_text(description),
        "description_surface": surface_text(description), "description_display": description,
        "body": "", "body_surface": "", "body_preview": "", "anchor": "", "anchor_surface": "",
        "language": "fa" if any("\\u0600" <= ch <= "\\u06ff" for ch in title + description) else "und",
        "page_url": page_url, "media_type": kind, "active": True,
        "quality": max(0.0, min(1.0, float(page_quality or 0) / 100.0)),
        "spam_risk": max(0.0, min(1.0, float(page_spam or 0) / 100.0)),
        "embedding": {"values": embedding},
    }
    fields.update(ranking_fields(
        host, page_spam, page_quality, site_spam, site_quality, site_trust,
        site_distrust, site_copied, site_pages, trusted, availability,
        checked_at, spam_signals, inbound_sites,
    ))
    if width is not None:
        fields["width"] = int(width)
    if height is not None:
        fields["height"] = int(height)
    if thumbnail_url:
        fields["thumbnail_url"] = thumbnail_url
    if duration:
        fields["duration"] = str(duration)
    return {"fields": fields}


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
                ranking = tuple(row[9:22])
                doc = media_document(
                    kind, row[0], row[1], row[2], row[3], row[4],
                    row[5], row[6], row[7], row[8], vector, ranking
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
    ranking_select = """
        pg.spam_score,COALESCE(pg.quality_score,50),
        COALESCE(sr.spam,0),COALESCE(sr.quality,50),COALESCE(sr.trust,0),
        COALESCE(sr.distrust,0),COALESCE(sr.copied,0),COALESCE(sr.pages,0),
        EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th
               WHERE th.host IN (COALESCE(mc.host,''),
                    CASE WHEN mc.host LIKE 'www.%' THEN substring(mc.host from 5)
                         ELSE 'www.' || COALESCE(mc.host,'') END)),
        COALESCE(h.availability,'unchecked'),h.checked_at,encode(pg.signals,'hex'),
        (SELECT COUNT(DISTINCT hl.source) FROM judge_snapshot.host_links hl
         WHERE hl.target IN (COALESCE(mc.host,''),
             CASE WHEN mc.host LIKE 'www.%' THEN substring(mc.host from 5)
                  ELSE 'www.' || COALESCE(mc.host,'') END)
           AND hl.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
           AND (EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=hl.source)
                OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr2
                          WHERE sr2.host=CASE WHEN hl.source LIKE 'www.%'
                               THEN substring(hl.source from 5) ELSE hl.source END
                            AND sr2.spam < 25))
           AND regexp_replace(lower(hl.source), '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)', ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)')
    """
    joins = """
        LEFT JOIN judge_snapshot.media_crawl_pages mc ON mc.url={page_url}
        LEFT JOIN judge_snapshot.pages pg ON pg.url={page_url}
        LEFT JOIN judge_snapshot.site_ratings sr
          ON sr.host=CASE WHEN mc.host LIKE 'www.%' THEN substring(mc.host from 5) ELSE mc.host END
        LEFT JOIN judge_snapshot.hosts h
          ON h.host=CASE WHEN mc.host LIKE 'www.%' THEN substring(mc.host from 5) ELSE mc.host END
    """
    image_query = f"""
        SELECT i.image_url,i.page_url,COALESCE(mc.host,''),i.title,i.alt,
               '',i.width,i.height,'',{ranking_select}
        FROM judge_snapshot.media_images i
        {joins.format(page_url='i.page_url')}
        WHERE (i.image_url,i.page_url)>(%s,%s)
        ORDER BY i.image_url,i.page_url
    """
    video_query = f"""
        SELECT v.video_url,v.page_url,COALESCE(mc.host,''),v.title,v.description,
               v.thumbnail_url,NULL,NULL,v.duration,{ranking_select}
        FROM judge_snapshot.media_videos v
        {joins.format(page_url='v.page_url')}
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

        # Do not publish a deceptively complete index if the Paida 1 spam scan
        # and its scored page/site data were not included in this immutable import.
        audit = conn.execute("""
            SELECT report FROM judge_snapshot.spam_audit_summary
            WHERE snapshot_id=%s
        """, (snapshot[0],)).fetchone()
        if not audit:
            raise RuntimeError("the imported dataset has no completed Spam Scan audit summary")
        spam_page_reviews = conn.execute(
            "SELECT COUNT(*) FROM judge_snapshot.spam_page_reviews WHERE snapshot_id=%s",
            (snapshot[0],),
        ).fetchone()[0]
        spam_site_reviews = conn.execute(
            "SELECT COUNT(*) FROM judge_snapshot.spam_site_reviews WHERE snapshot_id=%s",
            (snapshot[0],),
        ).fetchone()[0]
        page_score_counts = conn.execute("""
            SELECT COUNT(*), COUNT(spam_score), COUNT(quality_score), COUNT(signals)
            FROM judge_snapshot.pages
            WHERE body_z IS NOT NULL AND octet_length(body_z)>0
        """).fetchone()
        site_rating_count = conn.execute(
            "SELECT COUNT(*) FROM judge_snapshot.site_ratings"
        ).fetchone()[0]
        if page_score_counts[0] and page_score_counts[1] == 0:
            raise RuntimeError("no stored page spam scores were imported; refusing to build an unscored index")
        if site_rating_count == 0:
            raise RuntimeError("no site spam/quality ratings were imported; refusing to omit site-level ranking")
        if spam_page_reviews == 0 and spam_site_reviews == 0:
            raise RuntimeError("Spam Scan audit has no page or site review records")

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
            "source_row_counts": snapshot[2],
            "source_summary": snapshot[3],
            "spam_audit_summary": audit[0],
            "spam_page_reviews": spam_page_reviews,
            "spam_site_reviews": spam_site_reviews,
            "pages_with_spam_scores": page_score_counts[1],
            "pages_with_quality_scores": page_score_counts[2],
            "pages_with_raw_spam_signals": page_score_counts[3],
            "site_rating_records": site_rating_count,
            "spam_model": "Paida1 spam::rank_factor v3 (imported page/site scores)",
            "ranking_signals": ["page_spam", "site_spam", "page_quality", "site_quality",
                "trusted", "spam_signals", "inbound_sites", "authority_multiplier",
                "availability", "anchor_text", "domain", "surface_forms"],
            "ranking_config": {
                "lexical_field_weights": {
                    "title": 3.0, "description": 1.5, "body": 1.0,
                    "anchor": 2.0, "domain": 1.5, "domain_exact": 12.0,
                },
                "exact_phrase_bonuses": {"title": 4.0, "anchor": 3.0, "body": 2.0},
                "surface_form_multiplier": 1.5,
                "surface_field_weights": {
                    "title": 4.5, "description": 2.25, "body": 1.5,
                    "anchor": 3.0, "domain": 2.25,
                },
                "semantic_vector_weight": 2.0,
                "authority_multiplier": "min(1 + 0.15 * ln(1 + inbound_sites), 1.6)",
                "spam_rank_factor": "(1 - 0.9 * page_spam^2) * (1 - 0.5 * site_spam) * (1 + 0.2 * (page_quality - 0.5) + 0.2 * (site_quality - 0.5))",
                "freshness": "Paida1 Jalali-aware tiers; applied only to time-sensitive queries and news",
                "per_site_result_limit": 2,
            },
            "spam_model_metadata": {
                "version": 3,
                "signals_version": 2,
                "signals": ["host", "title", "betting", "invite", "drugs", "stuffing", "links", "news"],
                "weights": {
                    "base": -4.0, "host": 7.0, "title": 3.0, "betting": 3.0,
                    "invite": 3.0, "drugs": 5.0, "stuffing": 4.0, "links": 4.0,
                    "news": -1.5,
                },
                "spam_report_threshold": 70,
                "site_spam_threshold": 25,
                "site_prior": 10.0,
            },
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
