import argparse
import hashlib
import json
import os
from pathlib import Path

import joblib
import numpy as np
import requests
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import confusion_matrix, precision_score, recall_score

MODEL = "intfloat/multilingual-e5-small"
DIM = 384
VERSION = 3

def load_examples(path):
    rows = []
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        required = ("case_id", "query", "text", "label", "answerable", "split")
        if any(key not in row for key in required):
            raise ValueError(f"invalid candidate row at line {line_no}")
        if row["split"] not in ("train", "validation", "test") or row["label"] not in (0, 1):
            raise ValueError(f"invalid split/label at line {line_no}")
        rows.append(row)
    if not rows:
        raise ValueError("empty multi-document dataset")
    return rows

def embed(texts, url):
    vectors = []
    for start in range(0, len(texts), 32):
        batch = texts[start:start + 32]
        response = requests.post(url.rstrip("/") + "/embed", json={"inputs": batch, "truncate": True}, timeout=180)
        response.raise_for_status()
        values = response.json()
        if len(values) != len(batch):
            raise ValueError("embedding batch mismatch")
        for value in values:
            vector = np.asarray(value, dtype=np.float32)
            if vector.shape != (DIM,) or not np.isfinite(vector).all():
                raise ValueError("invalid E5 vector")
            vectors.append(vector)
    return vectors

def features(rows, vector_map):
    x = np.empty((len(rows), 1537), dtype=np.float32)
    y = np.asarray([row["label"] for row in rows], dtype=np.int64)
    for index, row in enumerate(rows):
        query_vector = vector_map["query: " + row["query"]]
        passage_vector = vector_map["passage: " + row["text"]]
        qnorm, pnorm = np.linalg.norm(query_vector), np.linalg.norm(passage_vector)
        x[index, :384] = query_vector
        x[index, 384:768] = passage_vector
        x[index, 768:1152] = np.abs(query_vector - passage_vector)
        x[index, 1152:1536] = query_vector * passage_vector
        x[index, -1] = float(query_vector @ passage_vector / (qnorm * pnorm)) if qnorm and pnorm else 0.0
    return x, y

def choose_threshold(y, scores, target):
    options = []
    for cutoff in sorted(set([0.0, 1.000001] + scores.tolist())):
        predicted = scores >= cutoff
        precision = precision_score(y, predicted, zero_division=0)
        recall = recall_score(y, predicted, zero_division=0)
        if predicted.sum() and precision >= target:
            options.append((recall, precision, float(cutoff)))
    return max(options)[2] if options else 1.000001

def evaluate(rows, y, scores, cutoff):
    predicted = (scores >= cutoff).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, predicted, labels=[0, 1]).ravel()
    cases = {}
    for row, accepted in zip(rows, predicted):
        case = cases.setdefault(row["case_id"], {
            "answerable": bool(row["answerable"]),
            "accepted_positive": False,
            "accepted_any": False
        })
        case["accepted_any"] = case["accepted_any"] or bool(accepted)
        case["accepted_positive"] = case["accepted_positive"] or bool(accepted and row["label"] == 1)
    answerable = [case for case in cases.values() if case["answerable"]]
    unanswerable = [case for case in cases.values() if not case["answerable"]]
    missed = sum(not case["accepted_positive"] for case in answerable)
    false_answers = sum(case["accepted_any"] for case in unanswerable)
    return {
        "candidate_count": len(rows),
        "candidate_precision": float(precision_score(y, predicted, zero_division=0)),
        "candidate_recall": float(recall_score(y, predicted, zero_division=0)),
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
        "query_groups": len(cases),
        "answerable_groups": len(answerable),
        "unanswerable_groups": len(unanswerable),
        "false_abstention_groups": int(missed),
        "false_answer_groups": int(false_answers),
        "false_abstention_rate": missed / len(answerable) if answerable else None,
        "false_answer_rate": false_answers / len(unanswerable) if unanswerable else None
    }

def dump(state, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    joblib.dump(state, temporary, compress=3)
    with temporary.open("rb+") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--embedding-url", required=True)
    parser.add_argument("--checkpoint-in", default="")
    parser.add_argument("--checkpoint-out", required=True)
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--target-precision", type=float, default=0.90)
    parser.add_argument("--positive-weight", type=float, default=2.0)
    parser.add_argument("--source-run-id", default="")
    args = parser.parse_args()
    if args.epochs < 1 or not 0.5 <= args.target_precision < 1 or args.positive_weight < 1:
        raise ValueError("invalid training configuration")

    rows = load_examples(args.dataset)
    groups = {split: [row for row in rows if row["split"] == split] for split in ("train", "validation", "test")}
    case_split = {}
    for split, split_rows in groups.items():
        for row in split_rows:
            previous = case_split.setdefault(row["case_id"], split)
            if previous != split:
                raise ValueError("question bundle leaked across data splits")
        if not split_rows or {row["label"] for row in split_rows} != {0, 1}:
            raise ValueError(f"{split} must contain both positive and negative candidates")
    if len({row["case_id"] for row in groups["train"] if row["label"] == 1}) < 2:
        raise ValueError("need at least two positive training query groups")

    selected = groups["train"] + groups["validation"] + groups["test"]
    unique_texts = list(dict.fromkeys(value for row in selected for value in ("query: " + row["query"], "passage: " + row["text"])))
    embedded = embed(unique_texts, args.embedding_url)
    vector_map = dict(zip(unique_texts, embedded))
    x, y = features(selected, vector_map)
    indices = {split: np.asarray([i for i, row in enumerate(selected) if row["split"] == split]) for split in groups}

    old = joblib.load(args.checkpoint_in) if args.checkpoint_in else None
    if old:
        if old.get("version") != VERSION or old.get("model") != MODEL or old.get("seed") != args.seed:
            raise ValueError("checkpoint version/model/seed mismatch")
        classifier = old["classifier"]
        if not hasattr(classifier, "classes_") or classifier.coef_.shape[1] != 1537 or not hasattr(classifier, "partial_fit"):
            raise ValueError("source is not a fitted compatible 1537-feature checkpoint")
    else:
        classifier = SGDClassifier(loss="log_loss", alpha=0.0001, random_state=args.seed, average=True)

    train_indices = indices["train"]
    train_y = y[train_indices]
    counts = np.bincount(train_y, minlength=2)
    sample_weights = np.asarray([
        len(train_y) / (2 * counts[int(label)]) * (args.positive_weight if label else 1.0)
        for label in train_y
    ])
    previous_epochs = int((old or {}).get("completed_epochs", 0) or 0)
    dataset_hash = hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest()

    for epoch in range(args.epochs):
        classifier.partial_fit(
            x[train_indices], train_y,
            classes=np.asarray([0, 1]) if not hasattr(classifier, "classes_") else None,
            sample_weight=sample_weights
        )
        dump({
            "version": VERSION, "model": MODEL, "seed": args.seed, "classifier": classifier,
            "cache": {}, "trained": [], "base_trained": [], "pending_new": [], "fingerprints": {},
            "data_sha256": dataset_hash, "training_plan_sha256": "multi-document-answer-quality-v2",
            "phase": "training", "status": "running", "completed_epochs": previous_epochs + epoch + 1,
            "target_epochs": previous_epochs + args.epochs, "rng_state": None, "fitted": True,
            "deployment_threshold": None, "training_objective": "multi-document answer-bearing evidence correctness",
            "source_run_id": args.source_run_id
        }, args.checkpoint_out)

    validation_indices = indices["validation"]
    cutoff = choose_threshold(y[validation_indices], classifier.predict_proba(x[validation_indices])[:, 1], args.target_precision)
    reports = {
        split: evaluate(groups[split], y[indices[split]], classifier.predict_proba(x[indices[split]])[:, 1], cutoff)
        for split in ("validation", "test")
    }
    state = joblib.load(args.checkpoint_out)
    state.update(
        phase="complete", status="complete", deployment_threshold=cutoff,
        completed_epochs=previous_epochs + args.epochs, target_epochs=previous_epochs + args.epochs
    )
    dump(state, args.checkpoint_out)

    metadata = {
        "status": "complete", "model": MODEL, "embedding_dimension": DIM,
        "feature_dimension": 1537, "classifier_parameters": int(classifier.coef_.size + classifier.intercept_.size),
        "source_checkpoint_run_id": args.source_run_id or None,
        "training_candidates": len(train_indices),
        "training_query_groups": len({row["case_id"] for row in groups["train"]}),
        "positive_candidates": int((train_y == 1).sum()), "negative_candidates": int((train_y == 0).sum()),
        "additional_epochs": args.epochs, "completed_epochs_total": previous_epochs + args.epochs,
        "threshold": cutoff, "target_precision": args.target_precision, "positive_weight": args.positive_weight,
        "dataset_sha256": dataset_hash,
        "candidate_counts": {split: len(groups[split]) for split in groups},
        "query_group_counts": {split: len({row["case_id"] for row in groups[split]}) for split in groups}
    }
    report = {"metadata": metadata, "splits": reports}
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "answer-quality-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / "answer-quality-summary.md").write_text(
        "# Multi-document answer quality training\n\n" + json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
