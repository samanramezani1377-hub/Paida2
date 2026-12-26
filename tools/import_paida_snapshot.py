#!/usr/bin/env python3
"""Import the latest Paida crawler, media-crawler and spam-audit artifacts.

All source SQLite databases are opened read-only. Their rows are copied into an
isolated PostgreSQL schema named judge_snapshot. No source database is modified.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

IMPORTER_VERSION = "1.0"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sqlite_open(path: Path):
    if not path.is_file():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    result = conn.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"SQLite integrity check failed for {path}: {result}")
    return conn


def table_names(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}


def columns(conn, table):
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def value(row, key, default=None):
    try:
        item = row[key]
    except (KeyError, IndexError):
        return default
    return default if item is None else item


def composite_key_hash(*parts: str) -> bytes:
    """Hash a tuple of UTF-8 strings without ambiguous concatenation."""
    digest = hashlib.sha256()
    for part in parts:
        encoded = (part or "").encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.digest()


def write_copy(conn, table: str, column_names: list[str], rows):
    statement = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
        sql.Identifier("judge_snapshot"),
        sql.Identifier(table),
        sql.SQL(", ").join(sql.Identifier(name) for name in column_names),
    )
    count = 0
    with conn.cursor().copy(statement) as copy:
        for row in rows:
            copy.write_row(tuple(row))
            count += 1
    return count


def batches(cursor, size=4000):
    while True:
        rows = cursor.fetchmany(size)
        if not rows:
            break
        yield rows


def import_main_database(pg, path: Path, batch_size: int):
    source = sqlite_open(path)
    existing = table_names(source)
    required = {"urls", "hosts", "site_ratings"}
    if not required.issubset(existing):
        raise RuntimeError(f"main Paida DB is missing required tables: {sorted(required - existing)}")

    counts = {}
    url_columns = set(columns(source, "urls"))
    if not {"url", "host", "text_z"}.issubset(url_columns):
        raise RuntimeError("Paida urls table does not have url, host and text_z columns")

    selected = columns(source, "urls")
    cur = source.execute("SELECT * FROM urls ORDER BY url")
    page_columns = [
        "url", "host", "depth", "next_fetch", "fetched_at", "http_status",
        "failures", "last_error", "title", "description", "body_z", "content_hash",
        "dirty", "source_published_days", "published_at", "is_news", "outbound_links",
        "text_chars", "spam_score", "quality_score", "external_links", "score_version",
        "signals", "simhash", "signals_version",
    ]
    total = 0
    for batch in batches(cur, batch_size):
        rows = []
        for source_row in batch:
            row = dict(zip(selected, source_row))
            published_days = value(row, "published")
            rows.append((
                value(row, "url"), value(row, "host"), int(value(row, "depth", 0) or 0),
                int(value(row, "next_fetch", 0) or 0), value(row, "fetched_at"),
                value(row, "status"), int(value(row, "failures", 0) or 0), value(row, "error"),
                value(row, "title"), value(row, "description"), value(row, "text_z"),
                value(row, "hash"), bool(value(row, "dirty", 0)),
                published_days, (int(published_days) * 86400 if published_days is not None else None),
                bool(value(row, "news", 0)), int(value(row, "outbound_links", 0) or 0),
                int(value(row, "text_chars", 0) or 0), value(row, "spam"),
                value(row, "quality"), value(row, "ext_links"), value(row, "score_v"),
                value(row, "signals"), value(row, "simhash"), value(row, "sig_v"),
            ))
        total += write_copy(pg, "pages", page_columns, rows)
        pg.commit()
        if total and total % 100_000 < batch_size:
            print(f"imported crawler URLs: {total:,}", flush=True)
    counts["pages"] = total

    table_mappings = {
        "hosts": ("hosts", {"host": "host", "seed": "seed", "discovery_state": "discovery_state",
                            "trial_requests": "trial_requests", "availability": "availability",
                            "checked_at": "checked_at", "check_detail": "check_detail"}),
        "host_links": ("host_links", {"target": "target", "source": "source", "last_seen": "last_seen"}),
        "anchors": ("anchors", {"target": "target", "source": "source", "anchor_text": "text"}),
        "anchor_observations": ("anchor_observations",
            {"target": "target", "source_page": "source_page", "source": "source",
             "anchor_text": "text", "last_seen": "last_seen"}),
        "trusted_hosts": ("trusted_hosts", {"host": "host"}),
        "foreign_hosts": ("foreign_hosts", {"host": "host"}),
        "turns": ("turns", {"site": "site", "turn": "turn"}),
        "sitemap_runs": ("sitemap_runs", {"host": "host", "next_fetch": "next_fetch"}),
        "redirect_hops": ("redirect_hops", {"url": "url", "hops": "hops"}),
        "robots": ("robots", {"origin": "origin", "host": "host", "body": "body", "fetched_at": "fetched_at"}),
        "index_rebuild": ("index_rebuild", {"id": "id", "target_version": "target_version",
                                             "completed_version": "completed_version"}),
        "index_tombstones": ("index_tombstones", {"url": "url", "created_at": "created_at"}),
        "news_backfill": ("news_backfill", {"id": "id", "cursor_rowid": "cursor_rowid",
                                             "max_rowid": "max_rowid", "complete": "complete"}),
        "site_spam": ("site_spam", {"host": "host", "checked": "checked", "bad": "bad"}),
        "site_ratings": ("site_ratings", {"host": "host", "spam": "spam", "quality": "quality",
                                          "pages": "pages", "trust": "trust", "distrust": "distrust",
                                          "copied": "copied"}),
    }
    for source_table, (dest_table, mapping) in table_mappings.items():
        if source_table not in existing:
            continue
        src_cols = set(columns(source, source_table))
        available = {dest: source_name for dest, source_name in mapping.items()
                     if source_name in src_cols}
        hash_keys = {
            "host_links": ("target", "source"),
            "anchors": ("target", "source"),
            "anchor_observations": ("target", "source_page"),
        }
        dest_cols = list(mapping.keys()) + (["pair_hash"] if source_table in hash_keys else [])
        select_cols = list(dict.fromkeys(available.values()))
        if not select_cols:
            counts[source_table] = 0
            continue
        statement = f'SELECT {", ".join(chr(34)+c+chr(34) for c in select_cols)} FROM "{source_table}"'
        src_cur = source.execute(statement)
        total = 0
        for batch in batches(src_cur, batch_size):
            rows = []
            for source_row in batch:
                raw = dict(zip(select_cols, source_row))
                mapped = {
                    dest: value(raw, source_name)
                    for dest, source_name in available.items()
                }
                row_values = [mapped.get(dest) for dest in mapping]
                if source_table in hash_keys:
                    row_values.append(composite_key_hash(
                        *(str(mapped[key] or "") for key in hash_keys[source_table])
                    ))
                rows.append(tuple(row_values))
            total += write_copy(pg, dest_table, dest_cols, rows)
            pg.commit()
        counts[source_table] = total
        print(f"imported {source_table}: {total:,}", flush=True)

    with pg.cursor().copy("COPY judge_snapshot.source_table_counts (source_table,row_count) FROM STDIN") as copy:
        for table_name, row_count in counts.items():
            copy.write_row((table_name, row_count))
    pg.commit()
    source.close()
    return counts


def verify_media_manifest(path: Path):
    bundle = json.loads(path.read_text(encoding="utf-8"))
    manifest = bundle.get("manifest", {})
    records = bundle.get("records", [])
    videos = bundle.get("videos", [])
    if manifest.get("dataset") != "paida-images":
        raise RuntimeError("media manifest dataset must be paida-images")
    if manifest.get("format_version") != 1:
        raise RuntimeError("unsupported media manifest format_version")
    if manifest.get("records") != len(records) or manifest.get("video_records", 0) != len(videos):
        raise RuntimeError("media manifest record counts do not match its payload")
    if manifest.get("version") != manifest.get("parent_version", -1) + 1:
        raise RuntimeError("media manifest version chain is not consecutive")
    payload = records if not videos else [records, videos]
    checksum = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if checksum != manifest.get("checksum"):
        raise RuntimeError("media manifest checksum mismatch")
    return bundle


def validate_inputs(args):
    main = sqlite_open(args.main_db)
    main_tables = table_names(main)
    if not {"urls", "hosts", "site_ratings"}.issubset(main_tables):
        raise RuntimeError("main crawler artifact does not contain a compatible Paida database")
    page_count = main.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    stored = main.execute("SELECT COUNT(*) FROM urls WHERE text_z IS NOT NULL").fetchone()[0]
    main.close()

    media = sqlite_open(args.media_db)
    media_tables = table_names(media)
    if not {"pages", "images", "videos", "producer_state"}.issubset(media_tables):
        raise RuntimeError("media artifact is missing one of its page/image/video tables")
    media_counts = {
        name: media.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        for name in ("pages", "images", "videos")
    }
    media.close()
    bundles = [verify_media_manifest(path) for path in args.media_manifest]
    headers = [bundle["manifest"] for bundle in bundles]
    if len(headers) < 2:
        raise RuntimeError("both independent Media Crawler manifests must be imported")
    if len({header["producer"] for header in headers}) != 1:
        raise RuntimeError("media manifests belong to different producers")
    ordered = sorted(headers, key=lambda header: int(header["version"]))
    for previous, current in zip(ordered, ordered[1:]):
        if int(current["parent_version"]) != int(previous["version"]):
            raise RuntimeError("media manifest artifacts do not form a consecutive version chain")

    spam_summary = json.loads((args.spam_audit_dir / "summary.json").read_text(encoding="utf-8"))
    for name in ("page-review.csv", "site-review.csv", "report.md"):
        if not (args.spam_audit_dir / name).is_file():
            raise RuntimeError(f"spam audit artifact is missing {name}")
    return {
        "main_known_urls": page_count,
        "main_pages_with_text": stored,
        "media_database": media_counts,
        "media_manifest": {
            "versions": [{"version": header["version"], "parent_version": header["parent_version"],
                          "image_changes": len(bundle["records"]), "video_changes": len(bundle["videos"]),
                          "checksum": header["checksum"]}
                         for header, bundle in zip(headers, bundles)],
        },
        "spam_audit": {
            "candidate_pages_for_manual_review": spam_summary.get("candidate_pages_for_manual_review", 0),
            "site_review_rows": spam_summary.get("site_review_rows", 0),
            "stored_pages": spam_summary.get("stored_pages", 0),
        },
    }


def import_media_database(pg, path: Path, manifest_paths: list[Path] | Path, batch_size: int):
    # Keep the helper backward-compatible for focused unit tests and one-manifest callers.
    if isinstance(manifest_paths, (str, Path)):
        manifest_paths = [Path(manifest_paths)]
    source = sqlite_open(path)
    counts = {}
    mappings = {
        "pages": ("media_crawl_pages", ["url", "host", "depth", "state", "last_seen", "retry_at"]),
        "images": ("media_images", ["image_url", "page_url", "alt", "title", "width", "height", "last_seen", "index_dirty"]),
        "videos": ("media_videos", ["video_url", "page_url", "title", "description", "thumbnail_url", "duration", "last_seen", "index_dirty"]),
        "meta": ("media_source_meta", ["key", "value"]),
        "producer_state": ("media_producer_state", ["producer", "last_version"]),
        "imports": ("media_import_history", ["producer", "version", "checksum", "imported_at", "records"]),
        "changes": ("media_pending_image_changes", ["id", "producer", "record_json"]),
        "video_changes": ("media_pending_video_changes", ["id", "producer", "record_json"]),
    }
    existing = table_names(source)
    for source_table, (dest_table, dest_cols) in mappings.items():
        if source_table not in existing:
            continue
        key_columns = {
            "images": ("image_url", "page_url"),
            "videos": ("video_url", "page_url"),
        }
        copy_columns = dest_cols + (["pair_hash"] if source_table in key_columns else [])
        cur = source.execute(f'SELECT {", ".join(chr(34)+c+chr(34) for c in dest_cols)} FROM "{source_table}"')
        total = 0
        for batch in batches(cur, batch_size):
            rows = []
            for source_row in batch:
                row = tuple(source_row)
                if source_table in key_columns:
                    row += (composite_key_hash(
                        *(str(source_row[dest_cols.index(key)] or "") for key in key_columns[source_table])
                    ),)
                rows.append(row)
            total += write_copy(pg, dest_table, copy_columns, rows)
            pg.commit()
        counts[source_table] = total

    manifest_counts = {}
    total_manifest_records = 0
    total_manifest_videos = 0
    for manifest_path in manifest_paths:
        bundle = verify_media_manifest(manifest_path)
        total_manifest_records += len(bundle.get("records", []))
        total_manifest_videos += len(bundle.get("videos", []))
        header = bundle["manifest"]
        with pg.cursor().copy(
            "COPY judge_snapshot.media_manifest "
            "(producer,version,parent_version,format_version,created_at,image_records,video_records,checksum,crawl_state) FROM STDIN"
        ) as copy:
            copy.write_row((header["producer"], header["version"], header["parent_version"],
                            header["format_version"], header["created_at"], header["records"],
                            header.get("video_records", 0), header["checksum"], header["crawl_state"]))
        pg.commit()
        for field, table in (("records", "media_manifest_image_changes"),
                             ("videos", "media_manifest_video_changes")):
            values = bundle.get(field, [])
            statement = sql.SQL("COPY judge_snapshot.{} (producer,version,ordinal,record) FROM STDIN").format(sql.Identifier(table))
            with pg.cursor().copy(statement) as copy:
                for ordinal, record in enumerate(values):
                    copy.write_row((header["producer"], header["version"], ordinal, Jsonb(record)))
            pg.commit()
            manifest_counts[f"v{header['version']}_{field}"] = len(values)
    counts["manifest_versions"] = len(manifest_paths)
    # Stable aggregate keys are consumed by CI and downstream snapshot summaries.
    counts["manifest_records"] = total_manifest_records
    counts["manifest_videos"] = total_manifest_videos
    counts.update(manifest_counts)
    source.close()
    return counts


def import_spam_audit(pg, directory: Path, snapshot_id: str):
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    report_markdown = (directory / "report.md").read_text(encoding="utf-8")
    pg.execute(
        "INSERT INTO judge_snapshot.spam_audit_summary(snapshot_id, report, report_markdown) VALUES (%s,%s,%s)",
        (snapshot_id, Jsonb(summary), report_markdown),
    )
    counts = {}
    for filename, table in (
        ("page-review.csv", "spam_page_reviews"),
        ("site-review.csv", "spam_site_reviews"),
    ):
        count = 0
        with (directory / filename).open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            stmt = sql.SQL("COPY judge_snapshot.{} (snapshot_id,row_number,review) FROM STDIN").format(
                sql.Identifier(table)
            )
            with pg.cursor().copy(stmt) as copy:
                for count, row in enumerate(reader, 1):
                    copy.write_row((snapshot_id, count, Jsonb(row)))
        pg.commit()
        counts[table] = count
    return summary, counts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url")
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--main-db", type=Path, required=True)
    parser.add_argument("--media-db", type=Path, required=True)
    parser.add_argument("--media-manifest", type=Path, nargs="+", required=True)
    parser.add_argument("--spam-audit-dir", type=Path, required=True)
    parser.add_argument("--source-manifest", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=4000)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--delete-source-databases-after-import", action="store_true")
    args = parser.parse_args()
    source_artifacts = json.loads(args.source_manifest.read_text(encoding="utf-8"))
    validation = validate_inputs(args)
    print("Input validation:")
    print(json.dumps(validation, ensure_ascii=False, indent=2))
    if args.validate_only:
        return
    if not args.database_url:
        raise RuntimeError("--database-url is required unless --validate-only is set")

    conn = psycopg.connect(args.database_url)
    try:
        existing = conn.execute(
            "SELECT import_status,source_artifacts FROM judge_snapshot.snapshot_imports WHERE snapshot_id=%s",
            (args.snapshot_id,),
        ).fetchone()
        if existing and existing[0] == "complete":
            if existing[1] == source_artifacts:
                print(f"snapshot {args.snapshot_id} is already imported; nothing changed")
                return
            raise RuntimeError("snapshot ID already exists with different source artifacts")

        if existing:
            conn.execute("DELETE FROM judge_snapshot.snapshot_imports WHERE snapshot_id=%s", (args.snapshot_id,))
            # No previous complete snapshot is ever deleted or replaced.
            for table in (
                "spam_page_reviews", "spam_site_reviews", "spam_audit_summary",
                "media_manifest_image_changes", "media_manifest_video_changes", "media_manifest",
                "media_pending_image_changes", "media_pending_video_changes",
                "media_import_history", "media_producer_state", "media_source_meta",
                "media_videos", "media_images", "media_crawl_pages",
                "source_table_counts", "site_ratings", "site_spam", "news_backfill",
                "index_tombstones", "index_rebuild", "robots", "redirect_hops",
                "sitemap_runs", "turns", "foreign_hosts", "trusted_hosts",
                "anchor_observations", "anchors", "host_links", "hosts", "pages",
            ):
                conn.execute(sql.SQL("TRUNCATE judge_snapshot.{}").format(sql.Identifier(table)))
            conn.commit()

        conn.execute(
            "INSERT INTO judge_snapshot.snapshot_imports(snapshot_id,import_status,source_artifacts,source_summary,importer_version) "
            "VALUES (%s,'importing',%s,%s,%s)",
            (args.snapshot_id, Jsonb(source_artifacts), Jsonb(validation), IMPORTER_VERSION),
        )
        conn.commit()

        main_counts = import_main_database(conn, args.main_db, args.batch_size)
        if args.delete_source_databases_after_import:
            args.main_db.unlink(missing_ok=True)
        media_counts = import_media_database(conn, args.media_db, args.media_manifest, args.batch_size)
        if args.delete_source_databases_after_import:
            args.media_db.unlink(missing_ok=True)
        spam_summary, spam_counts = import_spam_audit(conn, args.spam_audit_dir, args.snapshot_id)
        counts = {"crawler": main_counts, "media": media_counts, "spam_audit": spam_counts}
        conn.execute(
            "UPDATE judge_snapshot.snapshot_imports SET import_status='complete',row_counts=%s,source_summary=%s,completed_at=now() "
            "WHERE snapshot_id=%s",
            (Jsonb(counts), Jsonb(validation), args.snapshot_id),
        )
        conn.commit()
        print(json.dumps({"snapshot_id": args.snapshot_id, "status": "complete",
                          "row_counts": counts, "spam_summary": spam_summary}, ensure_ascii=False, indent=2))
    except Exception as error:
        conn.rollback()
        try:
            conn.execute(
                "UPDATE judge_snapshot.snapshot_imports SET import_status='failed' WHERE snapshot_id=%s",
                (args.snapshot_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
        raise error
    finally:
        conn.close()


if __name__ == "__main__":
    main()
