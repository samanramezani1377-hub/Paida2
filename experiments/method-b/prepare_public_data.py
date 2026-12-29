#!/usr/bin/env python3
"""Download and combine the official Persian MIRACL and PQuAD datasets with resumable stage files."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import requests
from datasets import load_dataset
import data_pipeline as dp

PQUAD_BASE = "https://raw.githubusercontent.com/AUT-NLP/PQuAD/main/Dataset"
PQUAD_FILES = {"train": "Train.json", "validation": "Validation.json", "test": "Test.json"}

def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def download(url, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".part")
    digest = hashlib.sha256()
    with requests.get(url, stream=True, timeout=(30, 180)) as response:
        response.raise_for_status()
        with partial.open("wb") as handle:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    handle.write(chunk)
                    digest.update(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(partial, path)
    return digest.hexdigest()

def pquad_rows(root):
    raw_dir = root / "raw" / "pquad"
    parts_dir = root / "parts"
    raw_dir.mkdir(parents=True, exist_ok=True)
    parts_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    hashes = {}
    for split, filename in PQUAD_FILES.items():
        raw_path = raw_dir / filename
        if not raw_path.is_file() or raw_path.stat().st_size == 0:
            hashes[split] = download(f"{PQUAD_BASE}/{filename}", raw_path)
        else:
            hashes[split] = sha256(raw_path)
        part_path = parts_dir / f"pquad-{split}.jsonl"
        if not part_path.is_file() or part_path.stat().st_size == 0:
            tmp_path = part_path.with_suffix(".jsonl.tmp")
            class Args:
                pass
            args = Args()
            args.input = raw_path
            args.output = tmp_path
            args.corpus_output = ""
            args.license = "CC-BY-SA-4.0"
            args.source_url = "https://github.com/AUT-NLP/PQuAD"
            args.split = split
            dp.import_pquad(args)
            os.replace(tmp_path, part_path)
        rows.extend(dp.read_jsonl(part_path))
    return rows, hashes

def split_miracl_dev(rows):
    """MIRACL-fa has no judged public test split: halve dev, deterministically, into validation and test."""
    ordered = sorted(rows, key=lambda row: hashlib.sha256(row["query_id"].encode("utf-8")).hexdigest())
    for index, row in enumerate(ordered):
        row["split"] = "validation" if index % 2 == 0 else "test"

def miracl_rows(root):
    parts_dir = root / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    dataset = None
    rows = []
    counts = {}
    for source_split in ("train", "dev"):
        part_path = parts_dir / f"miracl-fa-{source_split}.jsonl"
        marker = part_path.with_suffix(".complete")
        valid_checkpoint = False
        if part_path.is_file() and marker.is_file():
            try:
                valid_checkpoint = marker.read_text(encoding="ascii").strip() == sha256(part_path)
            except OSError:
                valid_checkpoint = False
        if not valid_checkpoint:
            if dataset is None:
                dataset = load_dataset("miracl/miracl", "fa", revision="main", trust_remote_code=True)
            if source_split not in dataset:
                raise RuntimeError(f"MIRACL Persian split missing: {source_split}")
            tmp_path = part_path.with_suffix(".jsonl.tmp")
            count = positive = negative = 0
            with tmp_path.open("w", encoding="utf-8") as handle:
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
                    row = {
                        "query_id": f"miracl-fa-{source_split}-{qid}",
                        "query": str(item["query"]),
                        "split": "train" if source_split == "train" else "validation",
                        "source": {"dataset": "MIRACL", "dataset_version": "v1.0-fa", "split": source_split, "license": "Apache-2.0", "source_url": "https://huggingface.co/datasets/miracl/miracl"},
                        "candidates": candidates,
                    }
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                    count += 1
                    if count % 100 == 0:
                        handle.flush()
                        os.fsync(handle.fileno())
            with tmp_path.open("rb+") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, part_path)
            marker.write_text(sha256(part_path) + "\n", encoding="ascii")
        split_rows = dp.read_jsonl(part_path)
        # Applied after reading, so stage files restored from older runs are reassigned too.
        if source_split == "dev":
            split_miracl_dev(split_rows)
        positive = sum(c.get("label") == 1 for q in split_rows for c in q["candidates"])
        negative = sum(c.get("label") == 0 for q in split_rows for c in q["candidates"])
        counts[source_split] = {"queries": len(split_rows), "positive_pairs": positive, "explicit_negative_pairs": negative}
        rows.extend(split_rows)
    return rows, counts

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    combined = output / "public-combined.jsonl"
    manifest_path = output / "dataset-manifest.json"
    if combined.is_file() and manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if old.get("schema_version") == 3 and old.get("combined_sha256") == sha256(combined):
                print(json.dumps({"status": "reused-complete-dataset", "manifest": old}, ensure_ascii=False))
                return
        except (OSError, ValueError):
            pass
    pquad, pquad_hashes = pquad_rows(output)
    miracl, miracl_counts = miracl_rows(output)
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
    for split in ("validation", "test"):
        if not any(row["split"] == split and row["source"]["dataset"] == "MIRACL" for row in rows):
            raise RuntimeError(f"{split} has no MIRACL queries; ranking cannot be measured")
    dp.write_jsonl(combined, rows)
    manifest = {
        "schema_version": 3,
        "datasets": {
            "MIRACL": {"repository": "miracl/miracl", "language": "fa", "revision": "main", "license": "Apache-2.0", "split_mapping": {"train": "train", "dev": "validation+test (deterministic halves by query_id hash)"}, "counts": miracl_counts},
            "PQuAD": {"repository": "AUT-NLP/PQuAD", "license": "CC-BY-SA-4.0", "source_url": "https://github.com/AUT-NLP/PQuAD", "file_sha256": pquad_hashes},
        },
        "counts": counts,
        "combined_sha256": sha256(combined),
        "label_policy": "MIRACL positive_passages/negative_passages and PQuAD answerable/unanswerable annotations only; no unjudged or heuristic labels.",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
