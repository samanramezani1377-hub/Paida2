#!/usr/bin/env python3
"""Small bounded shared cache for E5 /embed vectors used by both evaluation tracks."""
import argparse
import hashlib
import json
import os
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import requests

DIM = 384


class EmbeddingCache:
    def __init__(self, upstream, max_entries):
        self.upstream = upstream.rstrip("/")
        self.max_entries = max_entries
        self.entries = OrderedDict()
        self.lock = threading.Lock()
        self.session = requests.Session()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    @staticmethod
    def key(text):
        return hashlib.sha256(text.encode("utf-8")).digest()

    def embed(self, texts):
        if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
            raise ValueError("request must contain a non-empty inputs array of strings")

        # Hold one lock through miss resolution: simultaneous identical requests
        # from E5 and Method B share one upstream inference instead of duplicating it.
        with self.lock:
            keys = [self.key(text) for text in texts]
            vectors = [None] * len(texts)
            missing_by_key = OrderedDict()
            for index, key in enumerate(keys):
                cached = self.entries.get(key)
                if cached is not None:
                    self.hits += 1
                    self.entries.move_to_end(key)
                    vectors[index] = cached
                else:
                    missing_by_key.setdefault(key, texts[index])

            if missing_by_key:
                self.misses += len(missing_by_key)
                response = self.session.post(
                    self.upstream + "/embed",
                    json={"inputs": list(missing_by_key.values()), "truncate": True},
                    timeout=180,
                )
                response.raise_for_status()
                rows = response.json()
                if not isinstance(rows, list) or len(rows) != len(missing_by_key):
                    raise ValueError("E5 returned an unexpected batch size")
                resolved = {}
                for key, row in zip(missing_by_key.keys(), rows):
                    vector = np.asarray(row, dtype=np.float32)
                    if vector.shape != (DIM,) or not np.isfinite(vector).all():
                        raise ValueError("E5 returned invalid embedding dimensions or values")
                    resolved[key] = vector.tobytes()

                for key, raw in resolved.items():
                    self.entries[key] = raw
                    self.entries.move_to_end(key)
                while len(self.entries) > self.max_entries:
                    self.entries.popitem(last=False)
                    self.evictions += 1

                for index, key in enumerate(keys):
                    if vectors[index] is None:
                        vectors[index] = resolved.get(key, self.entries.get(key))

            return [np.frombuffer(raw, dtype=np.float32).tolist() for raw in vectors]

    def stats(self):
        with self.lock:
            return {
                "entries": len(self.entries),
                "max_entries": self.max_entries,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
            }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--listen", default="127.0.0.1:8083")
    parser.add_argument("--max-entries", type=int, default=20000)
    args = parser.parse_args()
    cache = EmbeddingCache(args.upstream, args.max_entries)
    host, port = args.listen.rsplit(":", 1)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            elif self.path == "/stats":
                body = json.dumps(cache.stats()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path != "/embed":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                vectors = cache.embed(payload.get("inputs"))
                body = json.dumps(vectors, separators=(",", ":")).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                body = str(exc).encode()
                self.send_response(502)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, fmt, *values):
            print(fmt % values, flush=True)

    server = ThreadingHTTPServer((host, int(port)), Handler)
    print("Shared E5 embedding cache ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
