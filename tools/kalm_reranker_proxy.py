#!/usr/bin/env python3
"""KaLM Nano-R2 reranker exposed through Paida2's E5-compatible /embed adapter.

Non-pair embedding requests are forwarded to the shared E5 service so Vespa
retrieval remains identical. Query/passage batches are scored by KaLM and
P(yes) is encoded into the scalar consumed by the existing Rust answer scorer.
"""
import argparse
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import requests


MODEL_ID = "KaLM-Embedding/KaLM-Reranker-V1-Nano-R2"
COSINE_BASE = 0.45
COSINE_SCALE = 0.45
DIM = 384


def encode_probability(probability):
    value = float(np.clip(probability, 0.0, 1.0))
    return COSINE_BASE + COSINE_SCALE * value


def decode_pair_request(texts, last_query):
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        raise ValueError("request must contain a non-empty inputs array of strings")
    has_query = texts[0].startswith("query: ")
    passage_texts = texts[1:] if has_query else texts
    has_passages = bool(passage_texts) and all(t.startswith("passage: ") for t in passage_texts)
    if has_query and has_passages:
        return texts[0][7:], [t[9:] for t in passage_texts], True
    if not has_query and has_passages and last_query is not None:
        return last_query, [t[9:] for t in passage_texts], False
    return None


class KaLMScorer:
    def __init__(self, model_id, upstream, batch_size, chunk_size):
        import torch
        from sentence_transformers import CrossEncoder

        self.upstream = upstream.rstrip("/")
        self.session = requests.Session()
        self.lock = threading.Lock()
        self.last_query = None
        self.batch_size = batch_size
        self.model = CrossEncoder(
            model_id,
            trust_remote_code=True,
            device="cpu",
            model_kwargs={"dtype": torch.float32, "chunk_size": chunk_size},
        )
        self.model_id = model_id

    def embed(self, texts):
        response = self.session.post(
            self.upstream + "/embed",
            json={"inputs": texts, "truncate": True},
            timeout=180,
        )
        response.raise_for_status()
        vectors = np.asarray(response.json(), dtype=np.float32)
        if vectors.shape != (len(texts), DIM) or not np.isfinite(vectors).all():
            raise ValueError("E5 returned invalid embedding dimensions or values")
        return vectors.tolist()

    def score(self, query, passages):
        pairs = [(query, passage) for passage in passages]
        values = self.model.predict(
            pairs,
            batch_size=self.batch_size,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        scores = np.asarray(values, dtype=np.float32).reshape(-1)
        if scores.shape != (len(passages),) or not np.isfinite(scores).all():
            raise ValueError("KaLM returned invalid P(yes) scores")
        return np.clip(scores, 0.0, 1.0)

    def handle(self, payload):
        texts = payload.get("inputs")
        with self.lock:
            pair = decode_pair_request(texts, self.last_query)
            if pair is None:
                if isinstance(texts, list) and texts and isinstance(texts[0], str) and texts[0].startswith("query: "):
                    self.last_query = None
                return self.embed(texts)
            query, passages, has_query = pair
            probabilities = self.score(query, passages)
            if has_query:
                self.last_query = query
            output = []
            if has_query:
                basis = np.zeros(DIM, dtype=np.float32)
                basis[0] = 1.0
                output.append(basis.tolist())
            for probability in probabilities:
                scalar = encode_probability(probability)
                vector = np.zeros(DIM, dtype=np.float32)
                vector[0] = scalar
                vector[1] = math.sqrt(max(0.0, 1.0 - scalar * scalar))
                output.append(vector.tolist())
            return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-id", default=MODEL_ID)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--listen", default="127.0.0.1:8082")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--chunk-size", type=int, default=4)
    args = parser.parse_args()
    if args.batch_size < 1 or args.chunk_size < 1:
        parser.error("batch-size and chunk-size must be positive")
    scorer = KaLMScorer(args.model_id, args.upstream, args.batch_size, args.chunk_size)
    host, port = args.listen.rsplit(":", 1)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path != "/embed":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                vectors = scorer.handle(payload)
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
    print(f"{args.model_id} reranker proxy ready on {args.listen}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
