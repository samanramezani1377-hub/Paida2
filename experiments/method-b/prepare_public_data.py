#!/usr/bin/env python3
"""Download and combine the official Persian MIRACL and PQuAD datasets."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import requests
from datasets import load_dataset
import data_pipeline as dp

PQUAD_BASE = "https://raw.githubusercontent.com/AUT-NLP/PQuAD/main/Dataset"
PQUAD_FILES = {"train": "Train.json", "validation": "Validation.json", "test": "Test.json"}

def download(url, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with requests.get(url, stream=True, timeout=(30, 180)) as response:
        response.raise_for_status()
        with path.open("wb") as handle:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    handle.write(chunk)
                    digest.update(chunk)
    return digest.hexdigest()

def pquad_rows(root):
    rows = []
    hashes = {}
    for split, filename in PQUAD_FILES.items():
        path = root / filename
        url = f"{PQUAD_BASE}/{filename}"
        hashes[split] = download(url, path)
        class Args:
            pass
        args = Args()
        args.input = path
        args.output = root / f"pquad-{split}.jsonl"
        args.corpus_output = ""
        args.license = "CC-BY-SA-4.0"
        args.source_url = "https://github.com/AUT-NLP/PQuAD"
        args.split = split
        dp.import_pquad(args)
        rows.extend(dp.read_jsonl(args.output))
    return rows, hashes

def miracl_rows():
    dataset = load_dataset("miracl/miracl", "fa", revision="main", trust_remote_code=True)
    rows = []
    counts = {}
    for source_split, target_split in (("train", "train"), ("dev", "validation")):
        if source_split not in dataset:
            raise RuntimeError(f"MIRACL Persian split missing: {source_split}")
        count = positive = negative = 0
        for item in dataset[source_split]:
            qid = str(item["query_id"])
            candidates = []
            seen = set()
            for field, label in (("positive_passages", 1), ("negative_passages", 0)):
                for passage in item.get(field, []) or []:
                    did = str(passage.get("docid") or passage.get("doc_id") or "")
                    text = " ".join(x for x in (str(passage.get("title", "")).strip(), str(passage.get("text", "")).strip()) if x)
                    if not did or not text:
                        continue
                    if did in seen:
                        raise ValueError(f"duplicate MIRACL judgment for {qid}/{did}")
                    seen.add(did)
                    candidates.append({"doc_id": did, "text": text, "label": label, "label_source": "gold", "evidence_spans": []})
                    if label:
                        positive += 1
                    else:
                        negative += 1
            if not candidates:
                continue
            rows.append({
                "query_id": f"miracl-fa-{source_split}-{qid}",
                "query": str(item["query"]),
                "split": target_split,
                "source": {"dataset": "MIRACL", "dataset_version": "v1.0-fa", "split": source_split, "license": "Apache-2.0", "source_url": "https://huggingface.co/datasets/miracl/miracl"},
                "candidates": candidates,
            })
            count += 1
        counts[source_split] = {"queries": count, "positive_pairs": positive, "explicit_negative_pairs": negative}
    return rows, counts

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="paida2-method-b-data-") as temp:
        temp = Path(temp)
        pquad, pquad_hashes = pquad_rows(temp)
        miracl, miracl_counts = miracl_rows()
    rows = miracl + pquad
    if not rows:
        raise RuntimeError("public dataset preparation produced no queries")
    ids = [str(row["query_id"]) for row in rows]
    if len(ids) != len(set(ids)):
        raise RuntimeError("duplicate query IDs after combining datasets")
    counts = {}
    for split in ("train", "validation", "test"):
        subset = [row for row in rows if row["split"] == split]
        pairs = [candidate for row in subset for candidate in row["candidates"] if candidate.get("label") in (0, 1)]
        counts[split] = {
            "queries": len(subset),
            "judged_pairs": len(pairs),
            "positive_pairs": sum(candidate["label"] == 1 for candidate in pairs),
            "negative_pairs": sum(candidate["label"] == 0 for candidate in pairs),
        }
        if not pairs or {candidate["label"] for candidate in pairs} != {0, 1}:
            raise RuntimeError(f"{split} must contain both explicit positive and negative labels")
    destination = output / "public-combined.jsonl"
    dp.write_jsonl(destination, rows)
    manifest = {
        "schema_version": 1,
        "datasets": {
            "MIRACL": {"repository": "miracl/miracl", "language": "fa", "revision": "main", "license": "Apache-2.0", "split_mapping": {"train": "train", "dev": "validation"}, "counts": miracl_counts},
            "PQuAD": {"repository": "AUT-NLP/PQuAD", "license": "CC-BY-SA-4.0", "source_url": "https://github.com/AUT-NLP/PQuAD", "file_sha256": pquad_hashes},
        },
        "counts": counts,
        "combined_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "label_policy": "MIRACL positive_passages/negative_passages and PQuAD answerable/unanswerable annotations only; no unjudged or heuristic labels.",
    }
    (output / "dataset-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
