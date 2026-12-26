-- Immutable, isolated copy of the exact Paida source artifacts used by Judge.
-- This schema is never used by the live crawler and is only exposed through a
-- SELECT-only role in the manually-triggered Judge workflow.
CREATE SCHEMA IF NOT EXISTS judge_snapshot;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'paida_snapshot_reader') THEN
        CREATE ROLE paida_snapshot_reader NOLOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;
ALTER ROLE paida_snapshot_reader SET default_transaction_read_only = on;

CREATE TABLE IF NOT EXISTS judge_snapshot.snapshot_imports (
    snapshot_id TEXT PRIMARY KEY,
    import_status TEXT NOT NULL CHECK (import_status IN ('importing', 'complete', 'failed')),
    source_artifacts JSONB NOT NULL,
    row_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    importer_version TEXT NOT NULL DEFAULT '1'
);

-- Full crawler URL state. The original zstd-compressed body is preserved as BYTEA;
-- it is decoded only by the isolated read-only evaluator when a passage is needed.
CREATE TABLE IF NOT EXISTS judge_snapshot.pages (
    url TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    next_fetch BIGINT NOT NULL DEFAULT 0,
    fetched_at BIGINT,
    http_status INTEGER,
    failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    title TEXT,
    description TEXT,
    body_z BYTEA,
    content_hash TEXT,
    dirty BOOLEAN NOT NULL DEFAULT FALSE,
    source_published_days BIGINT,
    published_at BIGINT,
    is_news BOOLEAN NOT NULL DEFAULT FALSE,
    outbound_links INTEGER NOT NULL DEFAULT 0,
    text_chars INTEGER NOT NULL DEFAULT 0,
    spam_score SMALLINT,
    quality_score SMALLINT,
    external_links INTEGER,
    score_version INTEGER,
    signals BYTEA,
    simhash BIGINT,
    signals_version INTEGER
);
CREATE INDEX IF NOT EXISTS judge_pages_host_idx ON judge_snapshot.pages(host);
CREATE INDEX IF NOT EXISTS judge_pages_published_idx ON judge_snapshot.pages(published_at DESC)
    WHERE published_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS judge_pages_text_idx ON judge_snapshot.pages(url)
    WHERE body_z IS NOT NULL;

CREATE TABLE IF NOT EXISTS judge_snapshot.hosts (
    host TEXT PRIMARY KEY,
    seed INTEGER NOT NULL DEFAULT 0,
    discovery_state INTEGER NOT NULL DEFAULT 0,
    trial_requests INTEGER NOT NULL DEFAULT 0,
    availability TEXT NOT NULL DEFAULT 'unchecked',
    checked_at BIGINT,
    check_detail TEXT
);
CREATE TABLE IF NOT EXISTS judge_snapshot.host_links (
    target TEXT NOT NULL,
    source TEXT NOT NULL,
    last_seen BIGINT NOT NULL DEFAULT 0,
    pair_hash BYTEA GENERATED ALWAYS AS (
        sha256(convert_to(octet_length(convert_to(target, 'UTF8'))::text || ':' || target || source, 'UTF8'))
    ) STORED PRIMARY KEY
);
CREATE INDEX IF NOT EXISTS judge_host_links_target_idx ON judge_snapshot.host_links(target);
CREATE TABLE IF NOT EXISTS judge_snapshot.anchors (
    target TEXT NOT NULL,
    source TEXT NOT NULL,
    anchor_text TEXT NOT NULL,
    pair_hash BYTEA GENERATED ALWAYS AS (
        sha256(convert_to(octet_length(convert_to(target, 'UTF8'))::text || ':' || target || source, 'UTF8'))
    ) STORED PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS judge_snapshot.anchor_observations (
    target TEXT NOT NULL,
    source_page TEXT NOT NULL,
    source TEXT NOT NULL,
    anchor_text TEXT NOT NULL,
    last_seen BIGINT NOT NULL,
    pair_hash BYTEA GENERATED ALWAYS AS (
        sha256(convert_to(octet_length(convert_to(target, 'UTF8'))::text || ':' || target || source_page, 'UTF8'))
    ) STORED PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS judge_snapshot.trusted_hosts (host TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS judge_snapshot.foreign_hosts (host TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS judge_snapshot.turns (
    site TEXT PRIMARY KEY,
    turn INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.sitemap_runs (
    host TEXT PRIMARY KEY,
    next_fetch BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.redirect_hops (
    url TEXT PRIMARY KEY,
    hops INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.robots (
    origin TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    body BYTEA NOT NULL,
    fetched_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.index_rebuild (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    target_version TEXT,
    completed_version TEXT
);
CREATE TABLE IF NOT EXISTS judge_snapshot.index_tombstones (
    url TEXT PRIMARY KEY,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.news_backfill (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cursor_rowid BIGINT NOT NULL DEFAULT 0,
    max_rowid BIGINT NOT NULL DEFAULT 0,
    complete BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS judge_snapshot.site_spam (
    host TEXT PRIMARY KEY,
    checked BIGINT NOT NULL,
    bad BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.site_ratings (
    host TEXT PRIMARY KEY,
    spam DOUBLE PRECISION NOT NULL,
    quality DOUBLE PRECISION NOT NULL,
    pages BIGINT NOT NULL,
    trust DOUBLE PRECISION NOT NULL,
    distrust DOUBLE PRECISION NOT NULL,
    copied DOUBLE PRECISION NOT NULL
);

-- The Media Crawler is a separate dataset. Keep both image and video records
-- and all crawl state, without downloading media binaries.
CREATE TABLE IF NOT EXISTS judge_snapshot.media_crawl_pages (
    url TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    depth INTEGER NOT NULL,
    state INTEGER NOT NULL,
    last_seen BIGINT NOT NULL,
    retry_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS judge_media_pages_host_idx ON judge_snapshot.media_crawl_pages(host);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_images (
    image_url TEXT NOT NULL,
    page_url TEXT NOT NULL,
    alt TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    last_seen BIGINT NOT NULL,
    index_dirty BOOLEAN NOT NULL DEFAULT TRUE,
    pair_hash BYTEA GENERATED ALWAYS AS (
        sha256(convert_to(octet_length(convert_to(image_url, 'UTF8'))::text || ':' || image_url || page_url, 'UTF8'))
    ) STORED PRIMARY KEY
);
CREATE INDEX IF NOT EXISTS judge_media_images_page_idx ON judge_snapshot.media_images(page_url);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_videos (
    video_url TEXT NOT NULL,
    page_url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    thumbnail_url TEXT NOT NULL DEFAULT '',
    duration TEXT NOT NULL DEFAULT '',
    last_seen BIGINT NOT NULL,
    index_dirty BOOLEAN NOT NULL DEFAULT TRUE,
    pair_hash BYTEA GENERATED ALWAYS AS (
        sha256(convert_to(octet_length(convert_to(video_url, 'UTF8'))::text || ':' || video_url || page_url, 'UTF8'))
    ) STORED PRIMARY KEY
);
CREATE INDEX IF NOT EXISTS judge_media_videos_page_idx ON judge_snapshot.media_videos(page_url);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_source_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_pending_image_changes (
    id BIGINT PRIMARY KEY,
    producer TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_pending_video_changes (
    id BIGINT PRIMARY KEY,
    producer TEXT NOT NULL,
    record_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_producer_state (
    producer TEXT PRIMARY KEY,
    last_version BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_import_history (
    producer TEXT NOT NULL,
    version BIGINT NOT NULL,
    checksum TEXT NOT NULL,
    imported_at BIGINT NOT NULL,
    records BIGINT NOT NULL,
    PRIMARY KEY (producer, version)
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_manifest (
    producer TEXT NOT NULL,
    version BIGINT NOT NULL,
    parent_version BIGINT NOT NULL,
    format_version INTEGER NOT NULL,
    created_at BIGINT NOT NULL,
    image_records BIGINT NOT NULL,
    video_records BIGINT NOT NULL,
    checksum TEXT NOT NULL,
    crawl_state TEXT NOT NULL,
    PRIMARY KEY (producer, version)
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_manifest_image_changes (
    producer TEXT NOT NULL,
    version BIGINT NOT NULL,
    ordinal BIGINT NOT NULL,
    record JSONB NOT NULL,
    PRIMARY KEY (producer, version, ordinal)
);
CREATE TABLE IF NOT EXISTS judge_snapshot.media_manifest_video_changes (
    producer TEXT NOT NULL,
    version BIGINT NOT NULL,
    ordinal BIGINT NOT NULL,
    record JSONB NOT NULL,
    PRIMARY KEY (producer, version, ordinal)
);

-- Preserve the latest Spam Scan audit output separately from the page scores.
CREATE TABLE IF NOT EXISTS judge_snapshot.spam_audit_summary (
    snapshot_id TEXT PRIMARY KEY,
    report JSONB NOT NULL,
    report_markdown TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS judge_snapshot.source_table_counts (
    source_table TEXT PRIMARY KEY,
    row_count BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_snapshot.spam_page_reviews (
    snapshot_id TEXT NOT NULL,
    row_number BIGINT NOT NULL,
    review JSONB NOT NULL,
    PRIMARY KEY (snapshot_id, row_number)
);
CREATE TABLE IF NOT EXISTS judge_snapshot.spam_site_reviews (
    snapshot_id TEXT NOT NULL,
    row_number BIGINT NOT NULL,
    review JSONB NOT NULL,
    PRIMARY KEY (snapshot_id, row_number)
);

REVOKE ALL ON SCHEMA judge_snapshot FROM PUBLIC;
GRANT USAGE ON SCHEMA judge_snapshot TO paida_snapshot_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA judge_snapshot TO paida_snapshot_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA judge_snapshot
    GRANT SELECT ON TABLES TO paida_snapshot_reader;
