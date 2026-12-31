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
import re
import shutil
import signal
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Lock, local
from requests.adapters import HTTPAdapter
from vespa.application import Vespa
from urllib.parse import urlparse

import psycopg
import requests
import zstandard

from build_host_pagerank import normalize_host
from embedding_cache import EmbeddingCache, input_hash
from judge_text import index_stem_text, surface_text

DIMENSION = 384
INDEX_BUILD_FINGERPRINT = "paida2-main-v6-e5-small-384-tf-preserving-adaptive-feed-host-pagerank-vespa-8.763.13"
# Old v4/v5 checkpoints must first pass through the dedicated lexical-repair workflow.
COMPATIBLE_FINGERPRINTS = {INDEX_BUILD_FINGERPRINT}

_SHUTDOWN_REQUESTED = False


def request_graceful_shutdown(signum, _frame):
    """Stop scheduling new batches; finish in-flight embeddings/feeds before exit."""
    global _SHUTDOWN_REQUESTED
    if not _SHUTDOWN_REQUESTED:
        _SHUTDOWN_REQUESTED = True
        print(
            f"Received signal {signum}; draining in-flight batch and persisting the last confirmed Vespa checkpoint.",
            flush=True,
        )


def shutdown_requested() -> bool:
    return _SHUTDOWN_REQUESTED or time.time() >= float(os.environ.get("PAIDA_BUILD_DEADLINE") or "inf")


def runner_resource_profile():
    """Choose high-throughput but bounded parallelism from actual cgroup/host limits."""
    cpu_count = max(1, os.cpu_count() or 1)
    try:
        cpu_count = min(cpu_count, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max" and int(period) > 0:
            cpu_count = max(1, min(cpu_count, math.ceil(int(quota) / int(period))))
    except (OSError, ValueError):
        pass
    memory_limit_bytes = 0
    for candidate in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            raw = candidate.read_text().strip()
            if raw != "max":
                value = int(raw)
                if 0 < value < 1 << 60:
                    memory_limit_bytes = value
                    break
        except (OSError, ValueError):
            continue
    memory_total_bytes = memory_available_bytes = 0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                memory_total_bytes = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                memory_available_bytes = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    if memory_limit_bytes:
        usage_bytes = 0
        for candidate in (Path("/sys/fs/cgroup/memory.current"), Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")):
            try:
                usage_bytes = int(candidate.read_text().strip())
                break
            except (OSError, ValueError):
                continue
        cgroup_available = max(0, memory_limit_bytes - usage_bytes)
        memory_bytes = min(cgroup_available, memory_available_bytes) if memory_available_bytes else cgroup_available
    else:
        memory_bytes = memory_available_bytes or memory_total_bytes
    if not memory_bytes:
        memory_bytes = 8 * 1024**3
    runner_temp = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
    try:
        disk_free_bytes = shutil.disk_usage(runner_temp).free
    except OSError:
        disk_free_bytes = 0

    # Reserve CPU and memory headroom for Vespa, PostgreSQL and inference.
    if cpu_count >= 8 and memory_bytes >= 16 * 1024**3:
        default_batch = 128
    elif cpu_count >= 4 and memory_bytes >= 8 * 1024**3:
        default_batch = 64
    elif memory_bytes >= 4 * 1024**3:
        default_batch = 32
    else:
        default_batch = 16
    default_embed = min(8, max(1, cpu_count // 2))
    if memory_bytes < 8 * 1024**3:
        default_embed = min(default_embed, 2)
    if memory_bytes < 4 * 1024**3:
        default_embed = 1
    default_feed = min(96, max(8, cpu_count * 8))
    if disk_free_bytes and disk_free_bytes < 8 * 1024**3:
        default_batch = min(default_batch, 16)
        default_feed = min(default_feed, 16)
        default_embed = 1

    batch = int(os.environ.get("PAIDA_INDEX_BATCH_SIZE", str(default_batch)))
    feed_workers = int(os.environ.get("PAIDA_INDEX_FEED_WORKERS", str(default_feed)))
    embedding_workers = int(os.environ.get("PAIDA_INDEX_EMBED_WORKERS", str(default_embed)))
    return {
        "cpu_count": cpu_count,
        "memory_available_bytes": memory_bytes,
        "memory_limit_bytes": memory_limit_bytes or memory_total_bytes,
        "disk_free_bytes": disk_free_bytes,
        "batch_size": max(8, min(128, batch)),
        "feed_workers": max(4, min(128, feed_workers)),
        "embedding_workers": max(1, min(16, embedding_workers)),
        "selection": "cgroup-aware-cpu-memory-disk",
    }


RESOURCE_PROFILE = runner_resource_profile()
BATCH_SIZE = RESOURCE_PROFILE["batch_size"]
FEED_WORKERS = RESOURCE_PROFILE["feed_workers"]
EMBED_WORKERS = RESOURCE_PROFILE["embedding_workers"]
MAX_EMBED_PENDING_BATCHES = max(1, min(32, EMBED_WORKERS * 2))
FEED_CONNECTIONS = max(4, min(16, FEED_WORKERS // 4))
_THREAD_LOCAL = local()
_METRIC_LOCK = Lock()
_EMBEDDING_CACHE: EmbeddingCache | None = None


def worker_session():
    """One persistent HTTP connection pool per worker; no cross-thread Session sharing."""
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=2, pool_maxsize=2, max_retries=0)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _THREAD_LOCAL.session = session
    return session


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


def legacy_spam_components(host, page_spam, site_spam, page_quality,
                           site_quality, trusted=False, trust_override=True):
    effective_page_spam = 95.0 if page_spam is None and is_spam_host(host) else (page_spam or 0.0)
    effective_site_spam = 0.0 if trusted and trust_override else (site_spam or 0.0)
    spam = (1.0 - 0.9 * _unit_percent(effective_page_spam, 0.0) ** 2) * (
        1.0 - 0.5 * _unit_percent(effective_site_spam, 0.0)
    )
    quality = 1.0 + 0.2 * (_unit_percent(page_quality) - 0.5) + 0.2 * (
        _unit_percent(site_quality) - 0.5
    )
    return max(0.0, spam), max(0.0, quality)


def legacy_spam_rank_factor(host, page_spam, site_spam, page_quality,
                            site_quality, trusted=False):
    spam, quality = legacy_spam_components(
        host, page_spam, site_spam, page_quality, site_quality, trusted
    )
    return max(0.0, spam * quality)


def legacy_authority_multiplier(inbound_sites):
    return min(1.0 + 0.15 * math.log1p(max(0, int(inbound_sites or 0))), 1.6)


def ranking_fields(host, page_spam, page_quality, site_spam, site_quality,
                   site_trust, site_distrust, site_copied, site_pages,
                   trusted, availability, checked_at, spam_signals, inbound_sites,
                   pagerank=0.0):
    authority = legacy_authority_multiplier(inbound_sites)
    spam_penalty_factor, quality_factor = legacy_spam_components(
        host, page_spam, site_spam, page_quality, site_quality, trusted,
        trust_override=False,
    )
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
        "pagerank": min(1.0, max(0.0, float(pagerank or 0.0))),
        "authority": min(1.0, max(0.0, (authority - 1.0) / 0.6)),
        "authority_multiplier": authority,
        "spam_rank_factor": legacy_spam_rank_factor(
            host, page_spam, site_spam, page_quality, site_quality, trusted
        ),
        "spam_penalty_factor": spam_penalty_factor,
        "quality_factor": quality_factor,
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
        if state.get("build_fingerprint") not in COMPATIBLE_FINGERPRINTS:
            raise RuntimeError("index checkpoint is incompatible with the current schema/model/builder fingerprint")
        return state
    return {
        "snapshot_id": snapshot_id,
        "build_fingerprint": INDEX_BUILD_FINGERPRINT,
        "pages_last_url": "",
        "pages_processed": 0,
        "images_last_key": ["", ""],
        "images_processed": 0,
        "videos_last_key": ["", ""],
        "videos_processed": 0,
    }


def stop_after_batches(state: dict) -> None:
    """CI hook: interrupt after N confirmed batches to prove that resume works."""
    global _SHUTDOWN_REQUESTED
    limit = int(os.environ.get("PAIDA_STOP_AFTER_BATCHES") or 0)
    if limit and state["checkpoint_sequence"] >= limit:
        _SHUTDOWN_REQUESTED = True


def write_state(path: Path, state: dict) -> None:
    """Atomically persist a durable local checkpoint after a confirmed feed batch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    state["checkpoint_sequence"] = int(state.get("checkpoint_sequence", 0)) + 1
    state["checkpoint_written_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    if hasattr(os, "O_DIRECTORY"):
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def decode_body(blob, decompressor):
    if not blob:
        return ""
    raw = decompressor.decompress(bytes(blob), max_output_size=64 * 1024 * 1024)
    return raw.decode("utf-8", "replace")


def embed_batch(endpoint, texts, metrics, submitted_at=None):
    """Return vectors for texts, asking TEI only for inputs not seen before."""
    inputs = [f"passage: {text}" for text in texts]
    keys = [input_hash(value) for value in inputs]
    known = _EMBEDDING_CACHE.get_many(keys) if _EMBEDDING_CACHE is not None else {}
    missing = {}
    for key, value in zip(keys, inputs):
        if key not in known:
            missing.setdefault(key, value)
    with _METRIC_LOCK:
        metrics["embedding_cache_hits"] = metrics.get("embedding_cache_hits", 0) + len(inputs) - len(missing)
    elapsed = queue_wait = 0.0
    if missing:
        vectors, elapsed, queue_wait = request_embeddings(endpoint, list(missing.values()), metrics, submitted_at)
        fresh = list(zip(missing, vectors))
        if _EMBEDDING_CACHE is not None:
            _EMBEDDING_CACHE.put_many(fresh)
        known.update(fresh)
    return [known[key] for key in keys], elapsed, queue_wait


def request_embeddings(endpoint, inputs, metrics, submitted_at=None):
    # Each worker owns its request connection; concurrent calls never share a mutable Session.
    started = time.monotonic()
    queue_wait = max(0.0, started - submitted_at) if submitted_at is not None else 0.0
    with _METRIC_LOCK:
        metrics["embedding_client_queue_wait_seconds"] += queue_wait
        metrics["embedding_client_queue_wait_samples"] += 1
    response = worker_session().post(
        f"{endpoint.rstrip('/')}/embed",
        json={"inputs": inputs, "truncate": True},
        timeout=180,
    )
    response.raise_for_status()
    vectors = response.json()
    if not isinstance(vectors, list) or len(vectors) != len(inputs):
        raise RuntimeError("embedding service returned a wrong number of vectors")
    for vector in vectors:
        if len(vector) != DIMENSION or any(not math.isfinite(float(x)) for x in vector):
            raise RuntimeError("embedding service returned an invalid 384-dimensional vector")
    elapsed = time.monotonic() - started
    with _METRIC_LOCK:
        metrics["embedding_requests"] += 1
        metrics["embedding_documents"] += len(inputs)
        metrics["embedding_request_wall_seconds"] += elapsed
        metrics["embedding_max_request_seconds"] = max(metrics["embedding_max_request_seconds"], elapsed)
    return vectors, elapsed, queue_wait


RETRY_STATUSES = {429, 500, 502, 503, 504, 507}
FEED_ATTEMPTS = 6


_ILLEGAL_TEXT = re.compile(
    "[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\ud800-\\udfff\\ufdd0-\\ufdef"
    + "".join(chr(plane * 0x10000 + low) for plane in range(17) for low in (0xFFFE, 0xFFFF))
    + "]"
)


def clean_fields(document):
    return {"fields": {
        name: _ILLEGAL_TEXT.sub(" ", value) if isinstance(value, str) else value
        for name, value in document["fields"].items()
    }}


def feed_batch(vespa_app, documents, metrics):
    """Feed a bounded batch through PyVespa's asynchronous HTTP/2 client."""
    if not documents:
        return
    failures = []
    completed = 0
    started = time.monotonic()

    def on_result(response, document_id):
        nonlocal completed
        status = int(response.status_code)
        with _METRIC_LOCK:
            completed += 1
        if not 200 <= status < 300:
            body = response.json if isinstance(response.json, dict) else {}
            reason = body.get("message") or body.get("Exception") or ""
            failures.append((document_id, status, str(reason)[:300]))
        with _METRIC_LOCK:
            metrics["feed_http_requests"] += 1
            if not 200 <= status < 300:
                metrics["feed_failures"] += 1

    operations = [
        {"id": document_id, "fields": clean_fields(document)["fields"]}
        for document_id, document in documents
    ]
    vespa_app.feed_async_iterable(
        iter=operations,
        schema="paida",
        namespace="paida",
        callback=on_result,
        max_queue_size=max(1000, len(operations)),
        max_workers=FEED_WORKERS,
        max_connections=FEED_CONNECTIONS,
    )
    elapsed = time.monotonic() - started
    with _METRIC_LOCK:
        metrics["feed_client_wall_seconds"] += elapsed
    if failures:
        sample = ", ".join(f"{doc_id}: HTTP {status} {reason}" for doc_id, status, reason in failures[:5])
        raise RuntimeError(
            f"Vespa async feed failed for {len(failures)}/{len(operations)} documents: {sample}"
        )
    if completed != len(operations):
        raise RuntimeError(
            f"Vespa async feed callback count mismatch: {completed}/{len(operations)}"
        )


def page_document(row, body, embedding, pagerank=0.0):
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
        "doc_type": "page", "url": url, "site_host": host,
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
        "language": "fa" if any("\u0600" <= ch <= "\u06ff" for ch in body[:2000]) else "und",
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
        spam_signals, inbound_sites, pagerank,
    ))
    if published_at is not None and int(published_at) > 0:
        fields["published_at"] = int(published_at)
    if simhash is not None:
        fields["duplicate_fingerprint"] = int(simhash)
    return {"fields": fields}


def write_progress_metrics(state_path, metrics, state, phase, phase_started, run_started):
    """Atomically persist live metrics so cancellation still publishes useful telemetry."""
    path = Path(state_path).with_name("index-progress-metrics.json")
    payload = {
        "snapshot_id": metrics.get("snapshot_id"),
        "phase": phase,
        "captured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "run_elapsed_seconds": round(time.monotonic() - run_started, 3),
        "phase_elapsed_seconds": round(time.monotonic() - phase_started, 3),
        "pages_processed": int(state.get("pages_processed", 0)),
        "images_processed": int(state.get("images_processed", 0)),
        "videos_processed": int(state.get("videos_processed", 0)),
        "checkpoint_sequence": int(state.get("checkpoint_sequence", 0)),
        "source_document_counts": metrics.get("source_document_counts", {}),
        "runner_resource_profile": RESOURCE_PROFILE,
        "embedding_workers": EMBED_WORKERS,
        "feed_workers": FEED_WORKERS,
        "feed_connections": FEED_CONNECTIONS,
        "metrics": {key: value for key, value in metrics.items()
                    if key != "run_started_monotonic"
                    and isinstance(value, (int, float, str, bool, dict))},
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with temporary.open("r+b") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def drive_pipeline(pending, inflight, has_more, queue_next, feed_ready, metrics):
    """Prepare and feed on a separate thread so embedding workers are refilled meanwhile.

    Each pending item ends with (embedding_future, submitted_at). Only one feed is
    outstanding and the next starts after it succeeded, so checkpoints advance in
    source order and never past a failed batch.
    """
    with ThreadPoolExecutor(max_workers=1) as feeder:
        feeding = None
        while pending or feeding or (has_more() and not shutdown_requested()):
            if feeding is not None and feeding.done():
                feeding.result()
                feeding = None
            while (not shutdown_requested() and has_more()
                   and len(pending) < MAX_EMBED_PENDING_BATCHES
                   and len(inflight) < EMBED_WORKERS):
                queue_next()
            if feeding is None and pending and pending[0][-2].done():
                feeding = feeder.submit(feed_ready, *pending.pop(0))
                continue
            waiting = set(inflight)
            if feeding is not None:
                waiting.add(feeding)
            if waiting:
                started = time.monotonic()
                done, _ = wait(waiting, return_when=FIRST_COMPLETED)
                if feeding is None:
                    # Nothing to feed: the pipeline is waiting for embeddings.
                    metrics["embedding_wait_seconds"] += time.monotonic() - started
                inflight.difference_update(done)


def stage_timing(metrics, elapsed):
    """Share of wall time per stage. Stages overlap, so the shares need not add to 100%."""
    def share(seconds):
        return f"{100 * seconds / max(elapsed, 0.001):.0f}%"
    return (
        f"Embedding cache hits={metrics.get('embedding_cache_hits', 0):,}; "
        f"Stage timing: embed_busy={share(metrics['embedding_request_wall_seconds'] / EMBED_WORKERS)} "
        f"waiting_for_embed={share(metrics['embedding_wait_seconds'])} "
        f"prepare={share(metrics['prepare_seconds'])} "
        f"feed={share(metrics['feed_seconds'])} "
        f"fetch_decompress={share(metrics['source_fetch_seconds'] + metrics['decompression_seconds'])}"
    )


def run_pages(conn, vespa_app, embedding_url, state_path, state, decompressor, metrics, pagerank_scores):
    last_url = state.get("pages_last_url", "")
    processed = int(state.get("pages_processed", 0))
    cur = conn.cursor(name="main_source_pages")
    cur.itersize = BATCH_SIZE
    query_started = time.monotonic()
    cur.execute("""
        WITH eligible_host_links AS MATERIALIZED (
            SELECT
                CASE WHEN left(hl.target,4)='www.' THEN substring(hl.target from 5)
                     ELSE hl.target END AS normalized_host,
                COUNT(DISTINCT hl.source)::bigint AS inbound_sites
            FROM judge_snapshot.host_links hl
            WHERE hl.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
              AND (
                    EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=hl.source)
                    OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr
                              WHERE sr.host=hl.source AND sr.spam < 25)
                  )
              AND regexp_replace(lower(hl.source),
                    '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
                    ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
            GROUP BY 1
        )
        SELECT p.url,p.host,p.title,p.description,p.body_z,p.published_at,p.fetched_at,
               p.quality_score,p.spam_score,p.simhash,
               COALESCE(r.trust,0.0),COALESCE(r.spam,0.0),COALESCE(r.quality,50.0),
               COALESCE(r.distrust,0.0),COALESCE(r.copied,0.0),COALESCE(r.pages,0),
               EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th
                      WHERE th.host IN (p.host,
                        CASE WHEN left(p.host,4)='www.' THEN substring(p.host from 5)
                             ELSE 'www.' || p.host END)),
               COALESCE(h.availability,'unchecked'),h.checked_at,encode(p.signals,'hex'),
               COALESCE(hp.inbound_sites,0),
               COALESCE((SELECT string_agg(a.anchor_text,' ')
                         FROM (SELECT DISTINCT ao.anchor_text
                               FROM judge_snapshot.anchor_observations ao
                               WHERE md5(ao.target)=md5(p.url)
                                 AND ao.target=p.url
                                 AND ao.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
                                 AND (EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=ao.source)
                                      OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr
                                                WHERE sr.host=ao.source AND sr.spam < 25))
                                 AND regexp_replace(lower(ao.source), '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)', ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
                               ORDER BY ao.anchor_text LIMIT 20) a),''),
               p.score_version,p.signals_version
        FROM judge_snapshot.pages p
        LEFT JOIN judge_snapshot.site_ratings r
          ON r.host=CASE WHEN left(p.host,4)='www.' THEN substring(p.host from 5) ELSE p.host END
        LEFT JOIN judge_snapshot.hosts h
          ON h.host=CASE WHEN left(p.host,4)='www.' THEN substring(p.host from 5) ELSE p.host END
        LEFT JOIN eligible_host_links hp
          ON hp.normalized_host=CASE WHEN left(p.host,4)='www.' THEN substring(p.host from 5) ELSE p.host END
        WHERE p.body_z IS NOT NULL AND octet_length(p.body_z)>0 AND p.url>%s
        ORDER BY p.url
    """, (last_url,))
    metrics["source_query_seconds"] += time.monotonic() - query_started
    started = time.monotonic()
    run_initial_processed = processed
    pending = []
    inflight = set()
    exhausted = False

    def queue_next():
        nonlocal exhausted
        fetch_started = time.monotonic()
        rows = cur.fetchmany(BATCH_SIZE)
        metrics["source_fetch_seconds"] += time.monotonic() - fetch_started
        if not rows:
            exhausted = True
            return
        decompress_started = time.monotonic()
        bodies = [decode_body(row[4], decompressor) for row in rows]
        metrics["decompression_seconds"] += time.monotonic() - decompress_started
        texts = [f"{(row[2] or '')}\n{(row[3] or '')}\n{body[:1200]}"
                 for row, body in zip(rows, bodies)]
        submitted_at = time.monotonic()
        future = embed_pool.submit(embed_batch, embedding_url, texts, metrics, submitted_at)
        pending.append((rows, bodies, future, submitted_at))
        inflight.add(future)

    def feed_ready(rows, bodies, embedding_future, submitted_at):
        nonlocal processed, last_url
        vectors, embed_elapsed, queue_wait = embedding_future.result()

        prepare_started = time.monotonic()
        feed_documents = []
        for row, body, vector in zip(rows, bodies, vectors):
            if not body.strip() and not (row[2] or "").strip():
                continue
            doc = page_document(row, body, vector, pagerank_scores.get(normalize_host(row[1] or urlparse(row[0]).hostname), 0.0))
            feed_documents.append((stable_id("page", row[0]), doc))
        metrics["prepare_seconds"] += time.monotonic() - prepare_started
        feed_started = time.monotonic()
        feed_batch(vespa_app, feed_documents, metrics)
        metrics["feed_seconds"] += time.monotonic() - feed_started
        processed += len(feed_documents)
        last_url = rows[-1][0]
        state["pages_last_url"] = last_url
        state["pages_processed"] = processed
        state["checkpoint_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_state(state_path, state)
        stop_after_batches(state)
        metrics["pages_batches"] += 1
        metrics["pages_run_processed"] = processed - run_initial_processed
        metrics["pages_total_processed"] = processed
        write_progress_metrics(state_path, metrics, state, "pages", started, metrics["run_started_monotonic"])
        if metrics["pages_run_processed"] and metrics["pages_run_processed"] % 5000 < BATCH_SIZE:
            elapsed = max(time.monotonic() - started, 0.001)
            print(
                f"Vespa page feed: run={metrics['pages_run_processed']:,} new documents, "
                f"total={processed:,} documents ({metrics['pages_run_processed']/elapsed:.2f} new docs/s)",
                flush=True,
            )
            print(stage_timing(metrics, time.monotonic() - metrics["run_started_monotonic"]), flush=True)

    with ThreadPoolExecutor(max_workers=EMBED_WORKERS) as embed_pool:
        # Keep at most two batches per worker in memory and at most one active
        # request per worker. Refill freed workers as soon as any request completes.
        # Feed/checkpoint in source order so a slow earlier batch cannot be skipped.
        # On graceful shutdown, drain every submitted batch before returning.
        drive_pipeline(pending, inflight, lambda: not exhausted,
                       queue_next, feed_ready, metrics)
    cur.close()
    metrics["pages_seconds"] += time.monotonic() - started
    return processed

def media_document(kind, media_url, page_url, host, title, description,
                   thumbnail_url, width, height, duration, embedding, ranking, pagerank=0.0):
    title, description = title or "", description or ""
    host = host or (urlparse(page_url).hostname or "")
    (page_spam, page_quality, site_spam, site_quality, site_trust,
     site_distrust, site_copied, site_pages, trusted, availability,
     checked_at, spam_signals, inbound_sites) = ranking
    fields = {
        "doc_type": "media", "url": media_url, "site_host": host,
        "domain": index_stem_text(host.replace(".", " ")),
        "domain_surface": surface_text(host.replace(".", " ")),
        "domain_exact": host.removeprefix("www.").lower(),
        "title": index_stem_text(title), "title_surface": surface_text(title), "title_display": title,
        "description": index_stem_text(description),
        "description_surface": surface_text(description), "description_display": description,
        "body": "", "body_surface": "", "body_preview": "", "anchor": "", "anchor_surface": "",
        "language": "fa" if any("\u0600" <= ch <= "\u06ff" for ch in title + description) else "und",
        "page_url": page_url, "media_type": kind, "active": True,
        "quality": max(0.0, min(1.0, float(page_quality or 0) / 100.0)),
        "spam_risk": max(0.0, min(1.0, float(page_spam or 0) / 100.0)),
        "embedding": {"values": embedding},
    }
    fields.update(ranking_fields(
        host, page_spam, page_quality, site_spam, site_quality, site_trust,
        site_distrust, site_copied, site_pages, trusted, availability,
        checked_at, spam_signals, inbound_sites, pagerank,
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


def run_media_kind(conn, vespa_app, embedding_url, kind,
                   query, state_path, state, metrics, pagerank_scores):
    key_name = f"{kind}s_last_key"
    count_name = f"{kind}s_processed"
    last_key = state.get(key_name, ["", ""])
    processed = int(state.get(count_name, 0))
    cur = conn.cursor(name=f"main_source_media_{kind}")
    cur.itersize = BATCH_SIZE
    query_started = time.monotonic()
    cur.execute(query, (last_key[0], last_key[1]))
    metrics["source_query_seconds"] += time.monotonic() - query_started
    started = time.monotonic()
    run_initial_processed = processed
    pending = []
    inflight = set()
    exhausted = False

    def queue_next():
        nonlocal exhausted
        fetch_started = time.monotonic()
        rows = cur.fetchmany(BATCH_SIZE)
        metrics["source_fetch_seconds"] += time.monotonic() - fetch_started
        if not rows:
            exhausted = True
            return
        texts = [f"{row[3] or ''}\n{row[4] or ''}\n{row[1]}" for row in rows]
        submitted_at = time.monotonic()
        future = embed_pool.submit(embed_batch, embedding_url, texts, metrics, submitted_at)
        pending.append((rows, future, submitted_at))
        inflight.add(future)

    def feed_ready(rows, future, submitted_at):
        nonlocal processed, last_key
        vectors, embed_elapsed, queue_wait = future.result()

        prepare_started = time.monotonic()
        feed_documents = []
        for row, vector in zip(rows, vectors):
            ranking = tuple(row[9:22])
            doc = media_document(kind, row[0], row[1], row[2], row[3], row[4],
                                 row[5], row[6], row[7], row[8], vector, ranking,
                                 pagerank_scores.get(normalize_host(row[2] or urlparse(row[1]).hostname), 0.0))
            media_key = f"{kind}\n{row[1]}\n{row[0]}"
            feed_documents.append((stable_id("media", media_key), doc))
        metrics["prepare_seconds"] += time.monotonic() - prepare_started
        feed_started = time.monotonic()
        feed_batch(vespa_app, feed_documents, metrics)
        metrics["feed_seconds"] += time.monotonic() - feed_started
        processed += len(feed_documents)
        last_key = [rows[-1][0], rows[-1][1]]
        state[key_name] = last_key
        state[count_name] = processed
        state["checkpoint_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_state(state_path, state)
        stop_after_batches(state)
        metrics[f"{kind}_batches"] += 1
        metrics[f"{kind}s_run_processed"] = processed - run_initial_processed
        metrics[f"{kind}s_total_processed"] = processed
        write_progress_metrics(state_path, metrics, state, f"{kind}s", started, metrics["run_started_monotonic"])
        run_processed = metrics[f"{kind}s_run_processed"]
        if run_processed and run_processed % 5000 < BATCH_SIZE:
            elapsed = max(time.monotonic() - started, 0.001)
            print(
                f"Vespa {kind} feed: run={run_processed:,} new documents, "
                f"total={processed:,} documents ({run_processed/elapsed:.2f} new docs/s)",
                flush=True,
            )
            print(stage_timing(metrics, time.monotonic() - metrics["run_started_monotonic"]), flush=True)

    with ThreadPoolExecutor(max_workers=EMBED_WORKERS) as embed_pool:
        # Bound completed results in memory while keeping active workers busy.
        # Preserve source-order feeds so checkpoints remain monotonic and resumable.
        # On graceful shutdown, drain every submitted batch before returning.
        drive_pipeline(pending, inflight, lambda: not exhausted,
                       queue_next, feed_ready, metrics)
    cur.close()
    metrics[f"{kind}_seconds"] += time.monotonic() - started
    return processed

def run_media(conn, vespa_app, embedding_url, state_path, state, metrics, pagerank_scores):
    ranking_select = """
        pg.spam_score,COALESCE(pg.quality_score,50),
        COALESCE(sr.spam,0),COALESCE(sr.quality,50),COALESCE(sr.trust,0),
        COALESCE(sr.distrust,0),COALESCE(sr.copied,0),COALESCE(sr.pages,0),
        EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th
               WHERE th.host IN (COALESCE(mc.host,''),
                    CASE WHEN left(mc.host,4)='www.' THEN substring(mc.host from 5)
                         ELSE 'www.' || COALESCE(mc.host,'') END)),
        COALESCE(h.availability,'unchecked'),h.checked_at,encode(pg.signals,'hex'),
        COALESCE(hp.inbound_sites,0)
    """
    joins = """
        LEFT JOIN judge_snapshot.media_crawl_pages mc ON mc.url={page_url}
        LEFT JOIN judge_snapshot.pages pg ON pg.url={page_url}
        LEFT JOIN judge_snapshot.site_ratings sr
          ON sr.host=CASE WHEN left(mc.host,4)='www.' THEN substring(mc.host from 5) ELSE mc.host END
        LEFT JOIN judge_snapshot.hosts h
          ON h.host=CASE WHEN left(mc.host,4)='www.' THEN substring(mc.host from 5) ELSE mc.host END
        LEFT JOIN eligible_host_links hp
          ON hp.normalized_host=CASE WHEN left(COALESCE(mc.host,''),4)='www.'
                                     THEN substring(COALESCE(mc.host,'') from 5)
                                     ELSE COALESCE(mc.host,'') END
    """
    host_links_cte = """
        WITH eligible_host_links AS MATERIALIZED (
            SELECT
                CASE WHEN left(hl.target,4)='www.' THEN substring(hl.target from 5)
                     ELSE hl.target END AS normalized_host,
                COUNT(DISTINCT hl.source)::bigint AS inbound_sites
            FROM judge_snapshot.host_links hl
            WHERE hl.last_seen >= EXTRACT(EPOCH FROM NOW())::bigint - 15552000
              AND (
                    EXISTS(SELECT 1 FROM judge_snapshot.trusted_hosts th WHERE th.host=hl.source)
                    OR EXISTS(SELECT 1 FROM judge_snapshot.site_ratings sr2
                              WHERE sr2.host=CASE WHEN left(hl.source,4)='www.' THEN substring(hl.source from 5) ELSE hl.source END
                                AND sr2.spam < 25)
                  )
              AND regexp_replace(lower(hl.source),
                    '(specialis|socialis|commercialis|officialis|financialis|artificialis|racialis|provincialis)',
                    ' ', 'g') !~ '(backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|cialis|levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription)'
            GROUP BY 1
        )
    """
    image_query = host_links_cte + f"""
        SELECT i.image_url,i.page_url,COALESCE(mc.host,''),i.title,i.alt,
               '',i.width,i.height,'',{ranking_select}
        FROM judge_snapshot.media_images i
        {joins.format(page_url='i.page_url')}
        WHERE (i.image_url,i.page_url)>(%s,%s)
        ORDER BY i.image_url,i.page_url
    """
    video_query = host_links_cte + f"""
        SELECT v.video_url,v.page_url,COALESCE(mc.host,''),v.title,v.description,
               v.thumbnail_url,NULL,NULL,v.duration,{ranking_select}
        FROM judge_snapshot.media_videos v
        {joins.format(page_url='v.page_url')}
        WHERE (v.video_url,v.page_url)>(%s,%s)
        ORDER BY v.video_url,v.page_url
    """
    images = run_media_kind(
        conn, vespa_app, embedding_url, "image",
        image_query, state_path, state, metrics, pagerank_scores,
    )
    if shutdown_requested():
        return images, int(state.get("videos_processed", 0))
    videos = run_media_kind(
        conn, vespa_app, embedding_url, "video",
        video_query, state_path, state, metrics, pagerank_scores,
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
    signal.signal(signal.SIGINT, request_graceful_shutdown)
    signal.signal(signal.SIGTERM, request_graceful_shutdown)
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default=os.environ.get("PAIDA_DATABASE_URL"))
    parser.add_argument("--vespa-url", default=os.environ.get("PAIDA_VESPA_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--embedding-url", default=os.environ.get("PAIDA_EMBEDDING_URL", "http://127.0.0.1:8081"))
    parser.add_argument("--output", type=Path, default=Path("index-manifest.json"))
    parser.add_argument("--state-file", type=Path, default=Path("index-state.json"))
    parser.add_argument("--pagerank-file", type=Path, required=True)
    parser.add_argument("--embedding-cache", type=Path,
                        default=os.environ.get("PAIDA_EMBEDDING_CACHE") or None)
    args = parser.parse_args()
    global _EMBEDDING_CACHE
    if args.embedding_cache:
        _EMBEDDING_CACHE = EmbeddingCache(args.embedding_cache)
        print(f"Embedding cache: {len(_EMBEDDING_CACHE):,} stored vectors.", flush=True)
    if not args.database_url:
        parser.error("--database-url or PAIDA_DATABASE_URL is required")

    session = requests.Session()
    for endpoint in (f"{args.vespa_url.rstrip('/')}/state/v1/health",
                     f"{args.embedding_url.rstrip('/')}/health"):
        response = session.get(endpoint, timeout=30)
        response.raise_for_status()

    pagerank_payload = json.loads(args.pagerank_file.read_text(encoding="utf-8"))
    if pagerank_payload.get("algorithm") != "host-pagerank-v1" or not pagerank_payload.get("scores"):
        raise RuntimeError("missing or incompatible host PageRank data")
    pagerank_scores = pagerank_payload["scores"]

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
        if pagerank_payload.get("snapshot_id") != snapshot[0]:
            raise RuntimeError("host PageRank projection belongs to a different imported snapshot")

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

        source_document_counts = conn.execute("""
            SELECT
              (SELECT COUNT(*) FROM judge_snapshot.pages
               WHERE body_z IS NOT NULL AND octet_length(body_z)>0),
              (SELECT COUNT(*) FROM judge_snapshot.media_images),
              (SELECT COUNT(*) FROM judge_snapshot.media_videos)
        """).fetchone()
        source_document_counts = {
            "pages": int(source_document_counts[0]),
            "images": int(source_document_counts[1]),
            "videos": int(source_document_counts[2]),
        }

        state = read_state(args.state_file, snapshot[0])
        if state.get("build_fingerprint") != INDEX_BUILD_FINGERPRINT:
            # read_state has already established that this older fingerprint is explicitly compatible.
            # Promote the checkpoint before any new work so the final bundle has one canonical identity.
            state["build_fingerprint"] = INDEX_BUILD_FINGERPRINT
            write_state(args.state_file, state)
            print("Migrated compatible checkpoint fingerprint to the current builder identity.", flush=True)
        print(f"Resume position: pages={state['pages_processed']:,} "
              f"images={state['images_processed']:,} videos={state['videos_processed']:,}", flush=True)
        decompressor = zstandard.ZstdDecompressor()
        vespa_app = Vespa(url=args.vespa_url)
        metrics = {"embedding_requests": 0,
                   "embedding_documents": 0, "embedding_request_wall_seconds": 0.0,
                   "embedding_wait_seconds": 0.0,
                   "embedding_client_queue_wait_seconds": 0.0,
                   "embedding_client_queue_wait_samples": 0,
                   "embedding_max_request_seconds": 0.0, "feed_seconds": 0.0,
                   "prepare_seconds": 0.0,
                   "pages_run_processed": 0, "pages_total_processed": int(state.get("pages_processed", 0)),
                   "images_run_processed": 0, "videos_run_processed": 0,
                   "feed_connections": FEED_CONNECTIONS,
                   "source_query_seconds": 0.0, "source_fetch_seconds": 0.0,
                   "decompression_seconds": 0.0, "feed_http_requests": 0,
                   "feed_client_wall_seconds": 0.0, "feed_failures": 0,
                   "pages_seconds": 0.0, "image_seconds": 0.0, "video_seconds": 0.0,
                   "pages_batches": 0, "image_batches": 0, "video_batches": 0}
        print(
            "Build profile: "
            f"cpu={RESOURCE_PROFILE['cpu_count']} "
            f"memory_available_gib={RESOURCE_PROFILE['memory_available_bytes'] / 1024**3:.1f} "
            f"disk_free_gib={RESOURCE_PROFILE['disk_free_bytes'] / 1024**3:.1f} "
            f"batch={BATCH_SIZE} feed_workers={FEED_WORKERS} "
            f"embedding_workers={EMBED_WORKERS}",
            flush=True,
        )
        metrics["run_started_monotonic"] = time.monotonic()
        metrics["source_document_counts"] = source_document_counts
        metrics["snapshot_id"] = snapshot[0]
        phase_started = time.monotonic()
        pages = run_pages(
            conn, vespa_app, args.embedding_url,
            args.state_file, state, decompressor, metrics, pagerank_scores,
        )
        page_phase_seconds = time.monotonic() - phase_started
        if shutdown_requested():
            write_state(args.state_file, state)
            print("Graceful cancellation checkpoint complete after pages phase; resume is safe.", flush=True)
            return 130
        phase_started = time.monotonic()
        images, videos = run_media(
            conn, vespa_app, args.embedding_url,
            args.state_file, state, metrics, pagerank_scores,
        )
        media_phase_seconds = time.monotonic() - phase_started
        if shutdown_requested():
            write_state(args.state_file, state)
            print("Graceful cancellation checkpoint complete after media phase; resume is safe.", flush=True)
            return 130
        manifest = {
            "snapshot_id": snapshot[0],
            "build_status": "complete",
            "all_phases_completed": True,
            "final_checkpoint_sequence": int(state.get("checkpoint_sequence", 0)),
            "source_document_counts": source_document_counts,
            "index_kind": "paida2-main-search",
            "index_build_fingerprint": INDEX_BUILD_FINGERPRINT,
            "index_format_version": 1,
            "build_fingerprint": INDEX_BUILD_FINGERPRINT,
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
            "pagerank_summary": {key: pagerank_payload.get(key) for key in ("snapshot_id", "algorithm", "node_count", "edge_count", "iterations", "damping", "tolerance", "source_policy", "normalization")},
            "ranking_signals": ["page_spam", "site_spam", "page_quality", "site_quality",
                "trusted", "spam_signals", "inbound_sites", "authority_multiplier", "pagerank",
                "availability", "anchor_text", "domain", "surface_forms",
                "spam_penalty_factor", "quality_factor"],
            "judge_schema_version": 2,
            "ranking_profiles": [
                "default", "hybrid", "bm25_only", "bm25_pagerank",
                "hybrid_no_pagerank", "hybrid_full_no_pagerank",
                "hybrid_full_no_spam", "hybrid_full_no_quality",
                "hybrid_full_no_trust", "hybrid_full_no_authority", "hybrid_full",
            ],
            "spam_signal_codes": {
                "1": "short_content", "2": "repetition", "3": "link_heavy",
                "4": "title_stuffing", "5": "known_spam_host",
            },
            "known_spam_host_page_spam_floor": 0.98,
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
                "pagerank": "host-level PageRank from recent trusted/low-spam source links; normalized by maximum",
                "spam_rank_factor": "(1 - 0.9 * page_spam^2) * (1 - 0.5 * site_spam) * (1 + 0.2 * (page_quality - 0.5) + 0.2 * (site_quality - 0.5))",
                "spam_penalty_factor": "(1 - 0.9 * page_spam^2) * (1 - 0.5 * site_spam)",
                "quality_factor": "1 + 0.2 * (page_quality - 0.5) + 0.2 * (site_quality - 0.5)",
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
            "runner_resource_profile": RESOURCE_PROFILE,
            "phase_timings_seconds": {
                "pages_total": round(page_phase_seconds, 3),
                "media_total": round(media_phase_seconds, 3),
                "pages_query_decode_embed_feed": round(metrics["pages_seconds"], 3),
                "images": round(metrics["image_seconds"], 3),
                "videos": round(metrics["video_seconds"], 3),
                "source_query": round(metrics["source_query_seconds"], 3),
                "source_fetch": round(metrics["source_fetch_seconds"], 3),
                "decompression": round(metrics["decompression_seconds"], 3),
                # Sum of concurrent request durations; not wall-clock phase duration.
                "embedding_request_duration_sum_seconds": round(metrics["embedding_request_wall_seconds"], 3),
                "embedding_max_single_request_seconds": round(metrics["embedding_max_request_seconds"], 3),
                "embedding_wait_wall_seconds": round(metrics["embedding_wait_seconds"], 3),
                "embedding_requests": metrics["embedding_requests"],
                "embedding_documents": metrics["embedding_documents"],
                "embedding_documents_per_request": round(
                    metrics["embedding_documents"] / metrics["embedding_requests"], 2
                ) if metrics["embedding_requests"] else 0.0,
                "vespa_feed": round(metrics["feed_seconds"], 3),
                "vespa_feed_client_wall_seconds": round(metrics["feed_client_wall_seconds"], 3),
                "vespa_feed_operations": metrics["feed_http_requests"],
                "vespa_feed_failures": metrics["feed_failures"],
            },
            "batch_counts": {
                "pages": metrics["pages_batches"],
                "images": metrics["image_batches"],
                "videos": metrics["video_batches"],
            },
        }
        actual_document_counts = {"pages": pages, "images": images, "videos": videos}
        if actual_document_counts != source_document_counts:
            raise RuntimeError(
                f"indexed document counts {actual_document_counts} do not cover the full "
                f"source snapshot counts {source_document_counts}"
            )
        if manifest["vespa_page_count"] != pages:
            raise RuntimeError(
                f"Vespa page document count ({manifest['vespa_page_count']}) "
                f"does not exactly match confirmed page feeds ({pages})"
            )
        if manifest["vespa_media_count"] != images + videos:
            raise RuntimeError(
                f"Vespa media document count ({manifest['vespa_media_count']}) "
                f"does not exactly match confirmed image+video feeds ({images + videos})"
            )
        if int(state.get("checkpoint_sequence", 0)) <= 0:
            raise RuntimeError("final index checkpoint sequence is missing")
        for kind, count, cursor in (
            ("pages", pages, state.get("pages_last_url")),
            ("images", images, state.get("images_last_key")),
            ("videos", videos, state.get("videos_last_key")),
        ):
            if count > 0 and not cursor:
                raise RuntimeError(f"final {kind} checkpoint cursor is missing")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        print(
            "Build profile: "
            f"cpu={RESOURCE_PROFILE['cpu_count']} "
            f"memory_available_gib={RESOURCE_PROFILE['memory_available_bytes'] / 1024**3:.1f} "
            f"batch={BATCH_SIZE} feed_workers={FEED_WORKERS} "
            f"embedding_workers={EMBED_WORKERS} "
            f"feed_connections={FEED_CONNECTIONS} "
            f"feed_http_pool=thread-local keep-alive",
            flush=True,
        )


if __name__ == "__main__":
    try:
        raise SystemExit(main() or 0)
    except Exception:
        if os.environ.get("GITHUB_ACTIONS"):
            # Also publish the failure as an annotation, readable through the API.
            text = traceback.format_exc()[-3500:]
            text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::error title=Index build::{text}", flush=True)
        raise
