#!/usr/bin/env python3
"""Add a bounded, reproducible FineWeb2-IR Persian triplet sample to Method B training.

Only the training split is imported. Generated query/document pairs are explicitly
marked synthetic and are never admitted to validation or test.
"""
import argparse
import hashlib
import json
from pathlib import Path

DATASET_ID = "hotchpotch/bekko-embedding-v1-unsupervised"
DATASET_CONFIG = "hotchpotch-fineweb2-ir__fas_Arab__qd__triplet"
DATASET_REVISION = "cf5666e070284cb8e46ac5edfffcaf3ca123b848"
SOURCE_URL = "https://huggingface.co/datasets/" + DATASET_ID
DEFAULT_MAX_QUERIES = 25000
DEFAULT_MAX_NEGATIVES = 2


def _doc_id(text):
    return "fineweb2-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def convert_triplet_rows(rows, max_triplets=DEFAULT_MAX_QUERIES):
    """Convert a bounded stream of triplet rows; each row becomes one training query."""
    if max_triplets < 1:
        raise ValueError("max_triplets must be positive")
    result = []
    for index, item in enumerate(rows):
        if index >= max_triplets:
            break
        shared_id = str(item.get("shared_id", ""))
        query = str(item.get("query", "")).strip()
        positive = str(item.get("pos", "")).strip()
        negative = str(item.get("neg", "")).strip()
        if not shared_id or not query or not positive or not negative:
            raise ValueError("FineWeb2-IR triplet is missing shared_id/query/pos/neg")
        pos_id, neg_id = _doc_id(positive), _doc_id(negative)
        if pos_id == neg_id:
            raise ValueError("FineWeb2-IR positive and negative texts are identical")
        result.append({
            "query_id": f"fineweb2-ir-fa-{shared_id}-{index}",
            "query": query,
            "split": "train",
            "source": {
                "dataset": "FineWeb2-IR",
                "dataset_config": DATASET_CONFIG,
                "dataset_revision": DATASET_REVISION,
                "shared_id": shared_id,
                "license": "upstream FineWeb2/Common Crawl terms; see dataset card",
                "source_url": SOURCE_URL,
                "label_type": "synthetic_triplet",
            },
            "candidates": [
                {"doc_id": pos_id, "text": positive, "label": 1,
                 "label_source": "synthetic", "evidence_spans": []},
                {"doc_id": neg_id, "text": negative, "label": 0,
                 "label_source": "synthetic", "evidence_spans": []},
            ],
        })
    if not result:
        raise ValueError("FineWeb2-IR stream produced no usable triplets")
    return result


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dataset", required=True, help="prepared MIRACL + PQuAD JSONL")
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-triplets", type=int, default=DEFAULT_MAX_QUERIES)
    parser.add_argument("--max-negatives", type=int, default=DEFAULT_MAX_NEGATIVES)
    args = parser.parse_args()
    base_path, output_path = Path(args.base_dataset), Path(args.output)
    manifest_path = output_path.with_suffix(output_path.suffix + ".manifest.json")
    if args.max_triplets < 1:
        parser.error("--max-triplets must be positive")
    base_sha = sha256(base_path)
    if output_path.is_file() and manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (manifest.get("base_sha256") == base_sha
                    and manifest.get("max_triplets") == args.max_triplets
                    and manifest.get("dataset_revision") == DATASET_REVISION
                    and manifest.get("output_sha256") == sha256(output_path)):
                print(json.dumps({"status": "reused-complete-dataset", "manifest": manifest}, ensure_ascii=False))
                return
        except (OSError, ValueError):
            pass

    from datasets import load_dataset
    from data_pipeline import read_jsonl, write_jsonl

    stream = load_dataset(
        DATASET_ID, DATASET_CONFIG, split="train", streaming=True,
        revision=DATASET_REVISION,
    )
    fineweb_rows = convert_triplet_rows(
        stream, max_triplets=args.max_triplets
    )
    base_rows = read_jsonl(base_path)
    base_ids = {str(row["query_id"]) for row in base_rows}
    duplicates = base_ids.intersection(str(row["query_id"]) for row in fineweb_rows)
    if duplicates:
        raise ValueError("FineWeb2-IR query ID collision with base dataset")
    combined = base_rows + fineweb_rows
    write_jsonl(output_path, combined)
    manifest = {
        "dataset": DATASET_ID,
        "config": DATASET_CONFIG,
        "dataset_revision": DATASET_REVISION,
        "source_url": SOURCE_URL,
        "base_sha256": base_sha,
        "max_triplets": args.max_triplets,
        "fineweb2_triplets_imported": len(fineweb_rows),
        "fineweb2_queries_in_rows": len(fineweb_rows),
        "fineweb2_positive_pairs": sum(c["label"] == 1 for q in fineweb_rows for c in q["candidates"]),
        "fineweb2_synthetic_negative_pairs": sum(c["label"] == 0 for q in fineweb_rows for c in q["candidates"]),
        "fineweb2_split": "train_only",
        "validation_test_source": "unchanged MIRACL + PQuAD base dataset",
        "output_sha256": sha256(output_path),
        "license_note": "Follow upstream FineWeb2/Common Crawl and derived-dataset terms; verify before redistribution.",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
