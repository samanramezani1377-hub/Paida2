-- Versioned outbox acknowledgements prevent an older Vespa feed from
-- marking a concurrently updated page or media row as indexed.
ALTER TABLE pages
    ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 1;

ALTER TABLE media
    ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 1;

INSERT INTO paida_schema_version(version)
VALUES (2)
ON CONFLICT (version) DO NOTHING;
