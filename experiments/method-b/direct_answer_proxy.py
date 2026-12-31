#!/usr/bin/env python3
"""Drop-in E5 /embed proxy that substitutes Method B probabilities for query-passage pairs.

Non-pair embedding requests are forwarded unchanged to the original E5 service.
For pair scoring, probabilities are encoded on a reversible cosine-compatible
scale. The Rust Direct Answer path decodes them and applies the checkpoint's
validation-calibrated probability threshold for Method B only.
"""
import argparse
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import joblib
import numpy as np
import requests

DIM = 384


def validate_checkpoint_state(state):
    """Accept only fitted, calibrated checkpoints supported by the evaluator."""
    family = state.get("family", "sgd_method_b")
    if state.get("phase") != "complete" or state.get("fitted") is not True:
        raise ValueError("Direct Answer checkpoint is not successfully calibrated and complete")
    if state.get("model") != "intfloat/multilingual-e5-small":
        raise ValueError("unexpected Direct Answer embedding backbone")
    threshold = state.get("deployment_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
        raise ValueError("checkpoint has no valid deployment threshold")
    classifier = state.get("classifier")
    if family == "lightgbm_direct_answer":
        if state.get("version") != 1 or state.get("classifier_type") != "lightgbm":
            raise ValueError("unsupported LightGBM Direct Answer checkpoint")
        if state.get("feature_dimension") != 4 * DIM + 1 or not callable(getattr(classifier, "predict_proba", None)):
            raise ValueError("unexpected LightGBM Direct Answer classifier")
    else:
        if state.get("version") not in (3, 4):
            raise ValueError("unsupported Method B checkpoint version")
        if getattr(classifier, "coef_", None) is None or classifier.coef_.shape != (1, 4 * DIM + 1):
            raise ValueError("unexpected Method B classifier feature shape")
    return classifier, float(threshold)


class Scorer:
    def __init__(self, checkpoint, upstream):
        state = joblib.load(checkpoint)
        self.classifier, self.deployment_threshold = validate_checkpoint_state(state)
        self.upstream = upstream.rstrip("/")
        self.session = requests.Session()
        self.lock = threading.Lock()
        self.last_query = None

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
        return vectors

    def handle(self, payload):
        texts = payload.get("inputs")
        if not isinstance(texts, list) or not texts:
            raise ValueError("request must contain a non-empty inputs array")
        has_query = isinstance(texts[0], str) and texts[0].startswith("query: ")
        passage_batch = texts[1:] if has_query else texts
        has_passages = all(isinstance(t, str) and t.startswith("passage: ") for t in passage_batch)
        is_pair_batch = (has_query and len(texts) > 1 and has_passages) or (
            not has_query and has_passages
        )
        if not is_pair_batch:
            return self.embed(texts).tolist()

        with self.lock:
            if has_query:
                raw = self.embed(texts)
                query_vector = raw[0]
                self.last_query = query_vector.copy()
                passage_vectors = raw[1:]
            else:
                if self.last_query is None:
                    raise ValueError("passage batch arrived before its query batch")
                query_vector = self.last_query.copy()
                passage_vectors = self.embed(texts)

            qnorm = float(np.linalg.norm(query_vector))
            pnorms = np.linalg.norm(passage_vectors, axis=1)
            dots = passage_vectors @ query_vector
            cosines = np.divide(
                dots, qnorm * pnorms,
                out=np.zeros_like(dots, dtype=np.float32),
                where=(qnorm > 0) & (pnorms > 0),
            )
            X = np.empty((len(passage_vectors), 4 * DIM + 1), dtype=np.float32)
            X[:, :DIM] = query_vector
            X[:, DIM:2 * DIM] = passage_vectors
            X[:, 2 * DIM:3 * DIM] = np.abs(query_vector - passage_vectors)
            X[:, 3 * DIM:4 * DIM] = query_vector * passage_vectors
            X[:, -1] = cosines
            probabilities = self.classifier.predict_proba(X)[:, 1]
            encoded = np.clip(0.45 + 0.45 * probabilities, -1.0, 1.0)
            output = []
            if has_query:
                # The Rust evaluator expects one vector for the query followed by one per passage.
                query_basis = np.zeros(DIM, dtype=np.float32)
                query_basis[0] = 1.0
                output.append(query_basis.tolist())
            for cosine in encoded:
                vector = np.zeros(DIM, dtype=np.float32)
                vector[0] = cosine
                vector[1] = math.sqrt(max(0.0, 1.0 - float(cosine) ** 2))
                output.append(vector.tolist())
            return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--listen", default="127.0.0.1:8082")
    args = parser.parse_args()
    scorer = Scorer(args.checkpoint, args.upstream)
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
    print("Method B scorer proxy ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
