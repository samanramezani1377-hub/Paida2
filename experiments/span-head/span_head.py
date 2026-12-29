#!/usr/bin/env python3
"""Linear answer-span head over frozen multilingual-e5-small token vectors (PQuAD).

The head only marks where the answer starts and ends inside text already chosen;
it never generates text and never changes E5, so the search index is untouched.
"""
import argparse
import json
import random
import re
import time
from pathlib import Path

import numpy as np
import requests

MODEL = "intfloat/multilingual-e5-small"
DIM = 384
TEMPLATE_PREFIX = "query: {question} </s> "
MAX_SPAN_TOKENS = 30
HTTP_BATCH = 8
PQUAD_BASE = "https://raw.githubusercontent.com/AUT-NLP/PQuAD/main/Dataset"


def load_examples(path):
    """SQuAD-style records. Answers not found verbatim at their offset are searched in the context."""
    examples = []

    def visit(node):
        if isinstance(node, dict):
            context = node.get("context") or node.get("paragraph")
            for qa in node.get("qas", node.get("questions", [])) if context else []:
                question = qa.get("question") or qa.get("query")
                if not question:
                    continue
                spans = []
                for answer in qa.get("answers") or []:
                    text = str(answer.get("text", "")).strip()
                    start = answer.get("answer_start")
                    if not text:
                        continue
                    if not (isinstance(start, int) and context[start:start + len(text)] == text):
                        start = context.find(text)
                    if start >= 0:
                        spans.append((start, start + len(text)))
                impossible = bool(qa.get("is_impossible", False))
                if spans and not impossible:
                    examples.append({"question": question, "context": context, "spans": spans})
                elif impossible:
                    examples.append({"question": question, "context": context, "spans": []})
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(json.loads(Path(path).read_text(encoding="utf-8")))
    return examples


def download(split, directory):
    path = Path(directory) / f"{split}.json"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        response = requests.get(f"{PQUAD_BASE}/{split}.json", timeout=180)
        response.raise_for_status()
        path.write_bytes(response.content)
    return load_examples(path)


class Tei:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        info = self.session.get(self.url + "/info", timeout=30)
        info.raise_for_status()
        self.max_length = int(info.json()["max_input_length"])
        self.offset_unit = None

    def post(self, route, payload):
        response = self.session.post(self.url + route, json=payload, timeout=600)
        response.raise_for_status()
        return response.json()

    def raw_tokens(self, texts):
        return self.post("/tokenize", {"inputs": texts, "add_special_tokens": True})

    def vectors(self, texts):
        return [np.asarray(rows, dtype=np.float32)
                for rows in self.post("/embed_all", {"inputs": texts, "truncate": True})]

    def probe(self):
        """Stage 1: prove token vectors and Persian offsets line up before spending CPU on training."""
        word = "دماوند"
        long_text = TEMPLATE_PREFIX.format(question="ارتفاع دماوند چقدر است؟") + "ارتفاع دماوند ۵۶۱۰ متر است."
        tokens = self.raw_tokens([long_text])[0]
        stop = max(t["stop"] for t in tokens if t.get("stop") is not None and not t["special"])
        if stop == len(long_text):
            self.offset_unit = "char"
        elif stop == len(long_text.encode("utf-8")):
            self.offset_unit = "byte"
        else:
            raise RuntimeError(f"unknown offset unit: stop={stop} chars={len(long_text)}")
        spans = char_offsets(long_text, tokens, self.offset_unit)
        covered = "".join(long_text[a:b] for a, b in filter(None, spans))
        if covered.count(word) != 2:
            raise RuntimeError(f"offsets do not recover Persian text: {covered!r}")
        separator = [t for t in tokens if t["text"] == "</s>"]
        if len(separator) < 2:
            raise RuntimeError("the </s> separator was not tokenized as a special token")
        short_text = "query: سلام"
        alone = self.vectors([short_text])[0]
        batched = self.vectors([short_text, long_text])
        if alone.shape != batched[0].shape or alone.shape[1] != DIM:
            raise RuntimeError(f"token vectors are padded or wrong: {alone.shape} vs {batched[0].shape}")
        if len(batched[1]) != len(tokens):
            raise RuntimeError(f"token count mismatch: {len(batched[1])} vectors, {len(tokens)} tokens")
        drift = float(np.abs(alone - batched[0]).max())
        return {"offset_unit": self.offset_unit, "max_input_length": self.max_length,
                "tokens": len(tokens), "batch_vs_single_max_difference": drift}


def char_offsets(text, tokens, unit):
    """Per token (start, end) in characters, or None for special tokens."""
    if unit == "byte":
        index = {}
        position = 0
        for number, ch in enumerate(text):
            index[position] = number
            position += len(ch.encode("utf-8"))
        index[position] = len(text)
    result = []
    for token in tokens:
        if token["special"] or token.get("start") is None or token.get("stop") is None:
            result.append(None)
        elif unit == "byte":
            result.append((index[token["start"]], index[token["stop"]]))
        else:
            result.append((token["start"], token["stop"]))
    return result


def passage_item(example, offsets, vectors):
    """Keep token 0 (the "no answer" position) plus passage tokens; map gold chars to tokens."""
    base = len(TEMPLATE_PREFIX.format(question=example["question"]))
    keep, spans = [0], [None]
    for i, offset in enumerate(offsets[:len(vectors)]):
        if offset is not None and offset[1] > base:
            keep.append(i)
            spans.append((max(0, offset[0] - base), offset[1] - base))
    gold = None
    if not example["spans"]:
        gold = (0, 0)
    else:
        start, end = example["spans"][0]
        inside = [i for i, s in enumerate(spans) if s is not None and s[0] < end and s[1] > start]
        # An answer cut off by truncation is unusable for training, not "unanswerable".
        if inside and spans[inside[-1]][1] >= end:
            gold = (inside[0], inside[-1])
    return {"x": vectors[keep].astype(np.float16), "spans": spans, "gold": gold,
            "answers": [example["context"][a:b] for a, b in example["spans"]],
            "context": example["context"]}


def featurize(tei, examples, label):
    items = []
    started = time.monotonic()
    for i in range(0, len(examples), HTTP_BATCH):
        batch = examples[i:i + HTTP_BATCH]
        texts = [TEMPLATE_PREFIX.format(question=e["question"]) + e["context"] for e in batch]
        for example, text, tokens, vectors in zip(batch, texts, tei.raw_tokens(texts), tei.vectors(texts)):
            items.append(passage_item(example, char_offsets(text, tokens, tei.offset_unit), vectors))
        if (i // HTTP_BATCH) % 250 == 0:
            done = i + len(batch)
            print(f"{label}: {done}/{len(examples)} ({done / max(time.monotonic() - started, 0.001):.1f}/s)",
                  flush=True)
    return items


def softmax(z):
    z = z - z.max()
    e = np.exp(z)
    return e / e.sum()


def loss_and_grad(weights, bias, item):
    """Mean of the start and end cross-entropies for one example."""
    x = item["x"].astype(np.float32)
    logits = x @ weights + bias
    grad_w = np.zeros_like(weights)
    grad_b = np.zeros_like(bias)
    loss = 0.0
    for side, target in enumerate(item["gold"]):
        p = softmax(logits[:, side])
        loss -= 0.5 * float(np.log(p[target] + 1e-12))
        p[target] -= 1.0
        grad_w[:, side] = 0.5 * (x.T @ p)
        grad_b[side] = 0.5 * p.sum()
    return loss, grad_w, grad_b


def train(items, validation, epochs, seed, learning_rate=0.01, batch_size=32):
    items = [i for i in items if i["gold"] is not None]
    validation = [i for i in validation if i["gold"] is not None]
    rng = random.Random(seed)
    params = [np.zeros((DIM, 2), np.float32), np.zeros(2, np.float32)]
    moments = [np.zeros_like(p) for p in params]
    squares = [np.zeros_like(p) for p in params]
    step, best = 0, None
    for epoch in range(epochs):
        rng.shuffle(items)
        for start in range(0, len(items), batch_size):
            batch = items[start:start + batch_size]
            grads = [np.zeros_like(p) for p in params]
            for item in batch:
                _, grad_w, grad_b = loss_and_grad(*params, item)
                grads[0] += grad_w / len(batch)
                grads[1] += grad_b / len(batch)
            step += 1
            for p, g, m, v in zip(params, grads, moments, squares):
                m *= 0.9
                m += 0.1 * g
                v *= 0.999
                v += 0.001 * g * g
                p -= learning_rate * (m / (1 - 0.9 ** step)) / (np.sqrt(v / (1 - 0.999 ** step)) + 1e-8)
        loss = float(np.mean([loss_and_grad(*params, i)[0] for i in validation]))
        print(f"epoch {epoch + 1}/{epochs}: validation_loss={loss:.4f}", flush=True)
        if best is None or loss < best[0]:
            best = (loss, params[0].copy(), params[1].copy())
    return best[1], best[2]


def predict(weights, bias, item):
    """Best passage span and its margin over the "no answer" position."""
    logits = item["x"].astype(np.float32) @ weights + bias
    start, end = logits[:, 0], logits[:, 1]
    best = (-np.inf, 0, 0)
    for i in range(1, len(start)):
        window = end[i:i + MAX_SPAN_TOKENS]
        j = int(window.argmax())
        score = float(start[i] + window[j])
        if score > best[0]:
            best = (score, i, i + j)
    if best[1] == 0:
        return "", -np.inf
    text = item["context"][item["spans"][best[1]][0]:item["spans"][best[2]][1]]
    return text.strip(), best[0] - float(start[0] + end[0])


def normalize(text):
    text = text.translate(str.maketrans("يىك۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "ییک01234567890123456789"))
    return re.sub(r"[^\w]+", " ", text.lower()).split()


def f1(prediction, answer):
    p, a = normalize(prediction), normalize(answer)
    pool = list(a)
    common = 0
    for word in p:
        if word in pool:
            pool.remove(word)
            common += 1
    if not common:
        return float(p == a)
    precision, recall = common / len(p), common / len(a)
    return 2 * precision * recall / (precision + recall)


def scored(weights, bias, items):
    rows = []
    for item in items:
        text, margin = predict(weights, bias, item)
        rows.append({"margin": margin, "answerable": bool(item["answers"]),
                     "f1": max((f1(text, a) for a in item["answers"]), default=0.0),
                     "em": any(normalize(text) == normalize(a) for a in item["answers"])})
    return rows


def metrics(rows, threshold):
    shown = [r for r in rows if r["margin"] >= threshold]
    yes = [r for r in rows if r["answerable"]]
    no = [r for r in rows if not r["answerable"]]

    def mean(values):
        return float(np.mean(values)) if values else None

    return {
        "examples": len(rows),
        "overall_f1": mean([(r["f1"] if r["margin"] >= threshold else 0.0) if r["answerable"]
                            else float(r["margin"] < threshold) for r in rows]),
        "answerable_f1": mean([r["f1"] if r["margin"] >= threshold else 0.0 for r in yes]),
        "answerable_em": mean([float(r["em"] and r["margin"] >= threshold) for r in yes]),
        "unanswerable_rejected": mean([float(r["margin"] < threshold) for r in no]),
        "highlight_shown": len(shown) / len(rows) if rows else None,
        "f1_when_shown": mean([r["f1"] for r in shown]),
        "em_when_shown": mean([float(r["em"]) for r in shown]),
    }


def choose_threshold(rows):
    margins = np.asarray([r["margin"] for r in rows if np.isfinite(r["margin"])])
    candidates = np.quantile(margins, np.linspace(0, 1, 201))
    return float(max(candidates, key=lambda t: metrics(rows, t)["overall_f1"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedding-url", default="http://127.0.0.1:8081")
    parser.add_argument("--data-dir", default="data/span-head")
    parser.add_argument("--output-dir", default="span-head-output")
    parser.add_argument("--train-examples", type=int, default=20000)
    parser.add_argument("--epochs", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20261230)
    parser.add_argument("--probe-only", action="store_true")
    args = parser.parse_args()
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    tei = Tei(args.embedding_url)
    probe = tei.probe()
    print("probe: " + json.dumps(probe), flush=True)
    (out / "probe.json").write_text(json.dumps(probe, indent=2) + "\n", encoding="utf-8")
    if args.probe_only:
        return

    splits = {name: download(name, args.data_dir) for name in ("Train", "Validation", "Test")}
    random.Random(args.seed).shuffle(splits["Train"])
    items = {
        "Train": featurize(tei, splits["Train"][:args.train_examples], "train"),
        "Validation": featurize(tei, splits["Validation"][:2000], "validation"),
    }
    weights, bias = train(items["Train"], items["Validation"], args.epochs, args.seed)
    threshold = choose_threshold(scored(weights, bias, items["Validation"]))
    head = {"model": MODEL, "input_prefix": TEMPLATE_PREFIX, "max_span_tokens": MAX_SPAN_TOKENS,
            "threshold": threshold, "start_weights": weights[:, 0].tolist(),
            "end_weights": weights[:, 1].tolist(), "bias": bias.tolist()}
    (out / "span-head.json").write_text(json.dumps(head) + "\n", encoding="utf-8")
    items.pop("Train")

    items["Test"] = featurize(tei, splits["Test"], "test")
    report = {"probe": probe, "parameters": int(weights.size + bias.size),
              "train_examples": min(args.train_examples, len(splits["Train"])), "epochs": args.epochs,
              "threshold": threshold,
              "validation": metrics(scored(weights, bias, items["Validation"]), threshold),
              "test": metrics(scored(weights, bias, items["Test"]), threshold),
              "note": "F1/EM use this script's normalization, not the official PQuAD evaluator."}
    text = json.dumps(report, indent=2, ensure_ascii=False)
    (out / "report.json").write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
