#!/usr/bin/env python3
"""Build a deterministic Persian retrieval/QA bootstrap set for Method B."""
import argparse
import hashlib
import json
import random
import re
from collections import defaultdict
from pathlib import Path

import requests

WEB_REPO = "MCINext/persian-web-document-retrieval"
WEB_REVISION = "f1f69d34f1e9ad4991e334ebe5ef0b217b76b8e1"
MAX_CANDIDATES = 12


def stable_id(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).hexdigest()[:20]


def first_value(row, *keys, default=""):
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def download(url, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, stream=True, timeout=(30, 300))
    response.raise_for_status()
    with destination.open("wb") as handle:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                handle.write(chunk)
    return destination


def read_jsonl(path):
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"invalid JSONL at {path}:{line_no}") from exc


def convert_web_records(query_records, corpus_records, qrel_records, seed, max_queries):
    """Convert human-labelled Persian query/document relevance pairs into question groups."""
    queries = {
        str(first_value(row, "_id", "id", "query-id", "query_id")):
        str(first_value(row, "text", "query", "question")).strip()
        for row in query_records
    }
    needed_docs = set()
    grouped = defaultdict(lambda: {0: [], 1: []})
    for row in qrel_records:
        qid = str(first_value(row, "query-id", "query_id", "qid"))
        did = str(first_value(row, "corpus-id", "corpus_id", "docid"))
        score = int(first_value(row, "score", "label", "relevance", default=0))
        if qid and did:
            grouped[qid][1 if score > 0 else 0].append(did)
            needed_docs.add(did)

    corpus = {}
    for row in corpus_records:
        did = str(first_value(row, "_id", "id", "corpus-id", "corpus_id"))
        if did in needed_docs:
            title = str(first_value(row, "title")).strip()
            body = str(first_value(row, "text", "contents", "document")).strip()
            text = (title + "\n" + body).strip() if title and title not in body else body
            if text:
                corpus[did] = text[:6000]

    rng = random.Random(seed)
    eligible = [
        qid for qid, labels in grouped.items()
        if qid in queries and queries[qid] and
        any(did in corpus for did in labels[1]) and
        any(did in corpus for did in labels[0])
    ]
    eligible.sort()
    rng.shuffle(eligible)
    if max_queries > 0:
        eligible = eligible[:max_queries]

    output = []
    stats = {"eligible_query_groups": len(eligible), "missing_documents": 0}
    for qid in eligible:
        labels = grouped[qid]
        positives = list(dict.fromkeys(did for did in labels[1] if did in corpus))
        negatives = list(dict.fromkeys(did for did in labels[0] if did in corpus))
        if not positives or not negatives:
            continue
        rng.shuffle(positives)
        rng.shuffle(negatives)
        selected = [(did, 1) for did in positives[:4]]
        selected += [(did, 0) for did in negatives[:MAX_CANDIDATES - len(selected)]]
        if len(selected) < 2:
            continue
        case_id = "pweb-" + stable_id(qid)
        for index, (did, label) in enumerate(selected):
            output.append({
                "case_id": case_id, "query": queries[qid], "text": corpus[did],
                "label": label, "answerable": True, "split": "train",
                "dataset": WEB_REPO, "source_doc_id": did,
                "candidate_kind": "human_relevant_document" if label else "human_labelled_hard_negative",
                "candidate_index": index, "review_status": "human-reviewed-approved",
                "review_method": "source_dataset_human_query_document_relevance",
                "evidence_origin": "public_persian_web_qrels",
            })
        stats["candidate_rows"] = len(output)
        stats["answerable_groups"] = stats.get("answerable_groups", 0) + 1
    stats["candidate_rows"] = len(output)
    stats["answerable_groups"] = sum(1 for qid in eligible if qid in queries and queries[qid]
                                     and any(d in corpus for d in grouped[qid][1])
                                     and any(d in corpus for d in grouped[qid][0]))
    return output, stats


def build(output_path, seed, max_web_queries):
    """Build only from the human-labelled Persian Web Document Retrieval training split."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="paida2-persian-web-retrieval-") as temp:
        temp = Path(temp)
        base = f"https://huggingface.co/datasets/{WEB_REPO}/resolve/{WEB_REVISION}/"
        corpus_path = download(base + "corpus.jsonl?download=true", temp / "corpus.jsonl")
        queries_path = download(base + "queries.jsonl?download=true", temp / "queries.jsonl")
        qrels_path = download(base + "qrels/train.jsonl?download=true", temp / "qrels-train.jsonl")
        web_rows, web_stats = convert_web_records(
            read_jsonl(queries_path), read_jsonl(corpus_path), read_jsonl(qrels_path),
            seed, max_web_queries)

    if not web_rows:
        raise ValueError("No eligible Persian Web Document Retrieval training groups were generated")
    grouped = defaultdict(set)
    for row in web_rows:
        grouped[row["case_id"]].add(row["label"])
    invalid_groups = [case_id for case_id, labels in grouped.items() if labels != {0, 1}]
    if invalid_groups:
        raise ValueError(f"{len(invalid_groups)} generated query groups lack both relevance labels")
    if any(row["split"] != "train" for row in web_rows):
        raise ValueError("external bootstrap data must contain training rows only")

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for row in web_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\\n")

    manifest = {
        "seed": seed,
        "sources": {
            WEB_REPO: {
                "revision": WEB_REVISION,
                "license_status": "not_declared_in_dataset_card; verify before redistribution",
                "source_split": "train",
                "stats": web_stats,
            },
        },
        "candidate_rows": len(web_rows),
        "query_groups": len(grouped),
        "answerable_groups": len(grouped),
        "unanswerable_groups": 0,
        "training_only": True,
        "group_invariants": {
            "each_group_has_relevant_and_irrelevant_candidates": True,
            "labels_mean": "human-labelled query/document relevance, not global answerability",
        },
        "construction": "Human-labelled Persian web query/document relevance pairs; each question group contains at least one relevant and one irrelevant document.",
    }
    output_path.with_suffix(output_path.suffix + ".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--max-web-queries", type=int, default=15000)
    args = parser.parse_args()
    build(args.output, args.seed, args.max_web_queries)


if __name__ == "__main__":
    main()
