#!/usr/bin/env python3
"""Persistent content-addressed E5 vector cache (SQLite).

Commands:
  compact FILE  merge the write-ahead log before the file is uploaded
  export FILE   print a psql script that loads the cache into the server database:
                python3 tools/embedding_cache.py export FILE | psql "$PAIDA_DATABASE_URL" -v ON_ERROR_STOP=1
"""
from __future__ import annotations

import hashlib
import sqlite3
import struct
import sys
import threading

# Must equal EMBEDDING_CACHE_MODEL in src/index/mod.rs.
MODEL_KEY = "intfloat/multilingual-e5-small|tei-cpu-1.10|384|v1"
DIMENSION = 384
_PACK = struct.Struct(f"<{DIMENSION}f")


def input_hash(text: str) -> bytes:
    """text is the exact TEI input, including the "passage: " prefix."""
    return hashlib.sha256(text.encode("utf-8")).digest()


def encode(vector) -> bytes:
    return _PACK.pack(*vector)


def decode(blob: bytes) -> list[float]:
    return list(_PACK.unpack(blob))


class EmbeddingCache:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=60)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS embedding_cache(model TEXT NOT NULL, input_hash BLOB NOT NULL, "
            "vector BLOB NOT NULL, PRIMARY KEY(model, input_hash)) WITHOUT ROWID"
        )
        self.db.commit()

    def get_many(self, keys) -> dict:
        found = {}
        with self.lock:
            for key in set(keys):
                row = self.db.execute(
                    "SELECT vector FROM embedding_cache WHERE model=? AND input_hash=?", (MODEL_KEY, key)
                ).fetchone()
                if row:
                    found[key] = decode(row[0])
        return found

    def put_many(self, items) -> None:
        with self.lock:
            self.db.executemany(
                "INSERT OR IGNORE INTO embedding_cache VALUES (?,?,?)",
                [(MODEL_KEY, key, encode(vector)) for key, vector in items],
            )
            self.db.commit()

    def __len__(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]

    def close(self) -> None:
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.close()


def export(path, out) -> None:
    db = sqlite3.connect(str(path))
    out.write("BEGIN;\nCREATE TEMP TABLE incoming(model text, input_hash bytea, vector bytea) ON COMMIT DROP;\n")
    out.write("COPY incoming FROM stdin;\n")
    for model, key, vector in db.execute("SELECT model,input_hash,vector FROM embedding_cache"):
        out.write(f"{model}\t\\\\x{key.hex()}\t\\\\x{vector.hex()}\n")
    out.write("\\.\n")
    out.write("INSERT INTO embedding_cache(model,input_hash,vector) SELECT * FROM incoming "
              "ON CONFLICT (model,input_hash) DO NOTHING;\nCOMMIT;\n")
    db.close()


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("compact", "export"):
        raise SystemExit(__doc__)
    if sys.argv[1] == "export":
        export(sys.argv[2], sys.stdout)
    else:
        cache = EmbeddingCache(sys.argv[2])
        print(f"Embedding cache entries: {len(cache):,}")
        cache.close()
