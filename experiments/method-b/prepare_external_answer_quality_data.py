#!/usr/bin/env python3
"""Build a deterministic Persian retrieval/QA bootstrap set for Method B."""
import argparse
import hashlib
import json
import random
import re
import tempfile
from collections import defaultdict
from pathlib import Path

import requests

WEB_REPO = "MCINext/persian-web-document-retrieval"
WEB_REVISION = "f1f69d34f1e9ad4991e334ebe5ef0b217b76b8e1"
PQUAD_REVISION = "b1724102bdb2f00a61c8ca9f81250ceff9db1872"
PQUAD_URL = (
    "https://raw.githubusercontent.com/AUT-NLP/PQuAD/"
    + PQUAD_REVISION + "/Dataset/Train.json"
)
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


def flatten_pquad(payload):
    rows = []
    for article in payload.get("data", []):
        for paragraph in article.get("paragraphs", []):
            context = str(paragraph.get("context", "")).strip()
            if not context:
                continue
            for qa in paragraph.get("qas", []):
                question = str(qa.get("question", "")).strip()
                if not question:
                    continue
                answers = qa.get("answers", []) or []
                impossible = bool(qa.get("is_impossible", qa.get("is_unanswerable", not bool(answers))))
                answer = str(answers[0].get("text", "")).strip() if answers else ""
                if not impossible and not answer:
                    continue
                if not impossible and answer not in context:
                    continue
                rows.append({
                    "id": str(qa.get("id", "")), "question": question,
                    "context": context, "answer": answer, "answerable": not impossible,
                })
    return rows


def convert_pquad_payload(payload, seed, max_questions):
    """Use PQuAD's explicit answer-span/no-answer annotations as one-candidate groups."""
    examples = flatten_pquad(payload)
    rng = random.Random(seed + 17)
    rng.shuffle(examples)
    if max_questions > 0:
        examples = examples[:max_questions]
    output = []
    for index, item in enumerate(examples):
        answerable = bool(item["answerable"])
        output.append({
            "case_id": "pquad-" + stable_id(item["id"], item["question"], index),
            "query": item["question"], "text": item["context"][:6000],
            "label": int(answerable), "answerable": answerable, "split": "train",
            "dataset": "AUT-NLP/PQuAD", "candidate_kind":
                "answer_span_context" if answerable else "explicit_unanswerable_context",
            "candidate_index": 0, "review_status": "verified",
            "review_method": "crowdsourced_answer_span_or_explicit_no_answer_annotation",
            "evidence_origin": "public_pquad_train",
        })
    stats = {
        "source_questions": len(flatten_pquad(payload)),
        "selected_questions": len(output),
        "answerable_groups": sum(1 for row in output if row["answerable"]),
        "unanswerable_groups": sum(1 for row in output if not row["answerable"]),
        "candidate_rows": len(output),
    }
    return output, stats


def build(output_path, seed, max_web_queries, max_pquad_questions):
    with tempfile.TemporaryDirectory(prefix="paida2-persian-data-") as temp:
        temp = Path(temp)
        base = f"https://huggingface.co/datasets/{WEB_REPO}/resolve/{WEB_REVISION}/"
        corpus_path = download(base + "corpus.jsonl?download=true", temp / "corpus.jsonl")
        queries_path = download(base + "queries.jsonl?download=true", temp / "queries.jsonl")
        qrels_path = download(base + "qrels/train.jsonl?download=true", temp / "qrels-train.jsonl")
        web_rows, web_stats = convert_web_records(
            read_jsonl(queries_path), read_jsonl(corpus_path), read_jsonl(qrels_path),
            seed, max_web_queries)
        pquad_path = download(PQUAD_URL, temp / "pquad-train.json")
        pquad_payload = json.loads(pquad_path.read_text(encoding="utf-8"))
        pquad_rows, pquad_stats = convert_pquad_payload(
            pquad_payload, seed, max_pquad_questions)

    rows = web_rows + pquad_rows
    if not rows:
        raise ValueError("No external Persian training rows were generated")
    if any(row["split"] != "train" for row in rows):
        raise ValueError("external bootstrap data must contain training rows only")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    manifest = {
        "seed": seed,
        "sources": {
            WEB_REPO: {"revision": WEB_REVISION, "license": "not_declared_in_dataset_card",
                       "stats": web_stats},
            "AUT-NLP/PQuAD": {"revision": PQUAD_REVISION, "license": "CC-BY-SA-4.0",
                              "stats": pquad_stats},
        },
        "candidate_rows": len(rows),
        "answerable_groups": sum(1 for row in rows if row["answerable"] and row["candidate_index"] == 0),
        "unanswerable_groups": sum(1 for row in rows if not row["answerable"] and row["candidate_index"] == 0),
        "training_only": True,
        "construction": "Human-labelled Persian web query/document relevance pairs plus PQuAD answer-span and explicit no-answer examples.",
    }
    output_path.with_suffix(output_path.suffix + ".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--max-web-queries", type=int, default=15000)
    parser.add_argument("--max-pquad-questions", type=int, default=15000)
    args = parser.parse_args()
    build(args.output, args.seed, args.max_web_queries, args.max_pquad_questions)


if __name__ == "__main__":
    main()
