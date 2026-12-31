-- Content-addressed E5 vectors: an unchanged input is never embedded twice.
-- input_hash is SHA-256 of the exact TEI input (including "passage: ");
-- vector is 384 little-endian float32 values.
CREATE TABLE IF NOT EXISTS embedding_cache (
    model TEXT NOT NULL,
    input_hash BYTEA NOT NULL CHECK (octet_length(input_hash) = 32),
    vector BYTEA NOT NULL CHECK (octet_length(vector) = 1536),
    created_at BIGINT NOT NULL DEFAULT (EXTRACT(EPOCH FROM NOW())::bigint),
    PRIMARY KEY (model, input_hash)
);

INSERT INTO paida_schema_version(version) VALUES (6) ON CONFLICT (version) DO NOTHING;
