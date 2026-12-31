#!/usr/bin/env python3
"""Train a small LightGBM answer-evidence layer on frozen multilingual-E5 features."""
import argparse
import hashlib
import json
import os
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import requests
from sklearn.metrics import average_precision_score, confusion_matrix, precision_score, recall_score, roc_auc_score

MODEL = "intfloat/multilingual-e5-small"
DIM = 384
FEATURE_DIM = 4 * DIM + 1
CHECKPOINT_VERSION = 1
TRAINING_PLAN = "direct-answer-lightgbm-frozen-e5-v1"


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
        response = requests.post(url.rstrip("/") + "/embed",
                                 json={"inputs": batch, "truncate": True}, timeout=180)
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
    x = np.empty((len(rows), FEATURE_DIM), dtype=np.float32)
    y = np.asarray([row["label"] for row in rows], dtype=np.int64)
    for index, row in enumerate(rows):
        q = vector_map["query: " + row["query"]]
        p = vector_map["passage: " + row["text"]]
        qnorm, pnorm = float(np.linalg.norm(q)), float(np.linalg.norm(p))
        x[index, :DIM] = q
        x[index, DIM:2 * DIM] = p
        x[index, 2 * DIM:3 * DIM] = np.abs(q - p)
        x[index, 3 * DIM:4 * DIM] = q * p
        x[index, -1] = float(q @ p / (qnorm * pnorm)) if qnorm and pnorm else 0.0
    return x, y


def choose_threshold(y, scores, target):
    options = []
    for cutoff in sorted(set([0.0, 1.000001] + scores.tolist())):
        predicted = scores >= cutoff
        precision = precision_score(y, predicted, zero_division=0)
        recall = recall_score(y, predicted, zero_division=0)
        if predicted.sum() and precision >= target:
            options.append((recall, precision, float(cutoff)))
    return max(options)[2] if options else None


def choose_diagnostic_threshold(y, scores):
    options = []
    for cutoff in sorted(set(scores.tolist()), reverse=True):
        predicted = scores >= cutoff
        if predicted.any():
            options.append((precision_score(y, predicted, zero_division=0),
                            recall_score(y, predicted, zero_division=0), float(cutoff)))
    return max(options)[2] if options else None


def score_diagnostics(y, scores):
    positive, negative = scores[y == 1], scores[y == 0]

    def distribution(values):
        if not len(values):
            return None
        return {"count": int(len(values)), "min": float(np.min(values)),
                "p10": float(np.quantile(values, .10)), "median": float(np.median(values)),
                "p90": float(np.quantile(values, .90)), "max": float(np.max(values))}

    diagnostic = choose_diagnostic_threshold(y, scores)
    best = None
    if diagnostic is not None:
        predicted = scores >= diagnostic
        best = {"threshold": diagnostic, "predicted_positive": int(predicted.sum()),
                "precision": float(precision_score(y, predicted, zero_division=0)),
                "recall": float(recall_score(y, predicted, zero_division=0))}
    return {"positive_scores": distribution(positive), "negative_scores": distribution(negative),
            "roc_auc": float(roc_auc_score(y, scores)) if len(set(y.tolist())) == 2 else None,
            "average_precision": float(average_precision_score(y, scores)) if positive.size else None,
            "best_nonempty_operating_point_diagnostic_only": best}


def evaluate(rows, y, scores, threshold):
    predicted = (scores >= threshold).astype(np.int64)
    tn, fp, fn, tp = confusion_matrix(y, predicted, labels=[0, 1]).ravel()
    cases = {}
    for row, accepted in zip(rows, predicted):
        case = cases.setdefault(row["case_id"], {
            "answerable": bool(row["answerable"]), "accepted_positive": False, "accepted_any": False})
        case["accepted_any"] = case["accepted_any"] or bool(accepted)
        case["accepted_positive"] = case["accepted_positive"] or bool(accepted and row["label"] == 1)
    answerable = [v for v in cases.values() if v["answerable"]]
    unanswerable = [v for v in cases.values() if not v["answerable"]]
    missed = sum(not v["accepted_positive"] for v in answerable)
    false_answers = sum(v["accepted_any"] for v in unanswerable)
    return {
        "candidate_count": len(rows),
        "candidate_precision": float(precision_score(y, predicted, zero_division=0)),
        "candidate_recall": float(recall_score(y, predicted, zero_division=0)),
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
        "query_groups": len(cases), "answerable_groups": len(answerable),
        "unanswerable_groups": len(unanswerable),
        "false_abstention_groups": int(missed), "false_answer_groups": int(false_answers),
        "false_abstention_rate": missed / len(answerable) if answerable else None,
        "false_answer_rate": false_answers / len(unanswerable) if unanswerable else None,
    }


def evaluate_model(rows_by_split, indices, y, scores, target_precision):
    threshold = choose_threshold(y[indices["validation"]], scores["validation"], target_precision)
    diagnostic = choose_diagnostic_threshold(y[indices["validation"]], scores["validation"])
    operating = threshold if threshold is not None else diagnostic
    return {
        "deployment_ready": threshold is not None,
        "threshold": threshold,
        "diagnostic_threshold": diagnostic,
        "operating_threshold": operating,
        "operating_threshold_kind": "deployment" if threshold is not None else "diagnostic_only",
        "score_diagnostics": {s: score_diagnostics(y[indices[s]], scores[s])
                              for s in ("train", "validation", "test")},
        "splits": {s: evaluate(rows_by_split[s], y[indices[s]], scores[s], operating)
                   if operating is not None else None for s in ("train", "validation", "test")},
    }


def atomic_dump(state, path):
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
    parser.add_argument("--checkpoint-out", required=True)
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--seed", type=int, default=20261229)
    parser.add_argument("--target-precision", type=float, default=.90)
    parser.add_argument("--positive-weight", type=float, default=2.0)
    parser.add_argument("--n-estimators", type=int, default=600)
    parser.add_argument("--comparison-checkpoint", default="")
    args = parser.parse_args()
    if not .5 <= args.target_precision < 1 or args.positive_weight < 1:
        raise ValueError("invalid training configuration")
    if not 50 <= args.n_estimators <= 2000:
        raise ValueError("n_estimators must be between 50 and 2000")

    rows = load_examples(args.dataset)
    groups = {s: [r for r in rows if r["split"] == s] for s in ("train", "validation", "test")}
    case_split = {}
    for split, split_rows in groups.items():
        for row in split_rows:
            previous = case_split.setdefault(row["case_id"], split)
            if previous != split:
                raise ValueError("question bundle leaked across data splits")
        if not split_rows or {r["label"] for r in split_rows} != {0, 1}:
            raise ValueError(f"{split} must contain both positive and negative candidates")
    if len({r["case_id"] for r in groups["train"] if r["label"] == 1}) < 2:
        raise ValueError("need at least two positive training query groups")

    dataset_hash = hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest()
    selected = groups["train"] + groups["validation"] + groups["test"]
    unique_texts = list(dict.fromkeys(
        value for row in selected for value in ("query: " + row["query"], "passage: " + row["text"])))
    vector_map = dict(zip(unique_texts, embed(unique_texts, args.embedding_url)))
    x, y = features(selected, vector_map)
    indices = {s: np.asarray([i for i, r in enumerate(selected) if r["split"] == s], dtype=np.int64)
               for s in groups}

    train_indices = indices["train"]
    train_y = y[train_indices]
    counts = np.bincount(train_y, minlength=2)
    sample_weights = np.asarray([
        len(train_y) / (2 * counts[int(label)]) * (args.positive_weight if label else 1.0)
        for label in train_y], dtype=np.float32)

    classifier = lgb.LGBMClassifier(
        objective="binary", n_estimators=args.n_estimators, learning_rate=.025,
        num_leaves=15, max_depth=5, min_child_samples=35,
        subsample=.85, subsample_freq=1, colsample_bytree=.75,
        reg_alpha=1.0, reg_lambda=5.0, max_bin=127, n_jobs=2,
        random_state=args.seed, deterministic=True, force_col_wise=True, verbosity=-1)
    classifier.fit(
        x[train_indices], train_y, sample_weight=sample_weights,
        eval_set=[(x[indices["validation"]], y[indices["validation"]])],
        eval_metric="binary_logloss",
        callbacks=[lgb.early_stopping(50, verbose=False), lgb.log_evaluation(50)])

    best_iteration = int(classifier.best_iteration_ or args.n_estimators)
    model_scores = {s: classifier.predict_proba(x[indices[s]], num_iteration=best_iteration)[:, 1]
                    for s in ("train", "validation", "test")}
    lightgbm_result = evaluate_model(groups, indices, y, model_scores, args.target_precision)
    cosine_scores = {s: x[indices[s], -1].astype(np.float64) for s in groups}
    cosine_result = evaluate_model(groups, indices, y, cosine_scores, args.target_precision)

    comparison_result = None
    if args.comparison_checkpoint:
        old = joblib.load(args.comparison_checkpoint)
        old_classifier = old.get("classifier")
        if old.get("model") != MODEL or not callable(getattr(old_classifier, "predict_proba", None)):
            raise ValueError("comparison checkpoint is not a compatible frozen-E5 pair classifier")
        if old.get("data_sha256") != dataset_hash:
            raise ValueError("SGD comparison checkpoint was trained on a different dataset; comparison would not be fair")
        old_scores = {s: old_classifier.predict_proba(x[indices[s]])[:, 1]
                      for s in ("train", "validation", "test")}
        comparison_result = {
            "source_run_id": old.get("source_run_id"),
            "source_phase": old.get("phase"),
            "source_threshold": old.get("deployment_threshold"),
            **evaluate_model(groups, indices, y, old_scores, args.target_precision),
        }

    ready = lightgbm_result["deployment_ready"]
    state = {
        "version": CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
        "classifier_type": "lightgbm", "model": MODEL, "embedding_dimension": DIM,
        "feature_dimension": FEATURE_DIM, "classifier": classifier,
        "best_iteration": best_iteration, "seed": args.seed, "training_plan": TRAINING_PLAN,
        "training_objective": "multi-document answer-bearing evidence correctness",
        "dataset_sha256": dataset_hash, "deployment_threshold": lightgbm_result["threshold"],
        "phase": "complete" if ready else "calibration_failed",
        "status": "complete" if ready else "calibration_failed", "fitted": True,
    }
    atomic_dump(state, args.checkpoint_out)

    report = {
        "metadata": {
            "status": state["status"], "deployment_ready": ready, "model": MODEL,
            "classifier_family": "LightGBM", "embedding_model_frozen": True,
            "embedding_dimension": DIM, "feature_dimension": FEATURE_DIM,
            "best_iteration": best_iteration, "requested_estimators": args.n_estimators,
            "target_precision": args.target_precision, "positive_weight": args.positive_weight,
            "training_candidates": len(train_indices),
            "positive_candidates": int((train_y == 1).sum()),
            "negative_candidates": int((train_y == 0).sum()), "dataset_sha256": dataset_hash,
        },
        "models": {"lightgbm": lightgbm_result, "e5_cosine_baseline": cosine_result,
                   "sgd_reference": comparison_result},
    }
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "lightgbm-answer-quality-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = [
        "# Direct Answer LightGBM comparison", "",
        f"- Deployment ready: {ready}", f"- Frozen embedding model: {MODEL}",
        f"- Best iteration: {best_iteration}", f"- Dataset SHA-256: {dataset_hash}", "",
        "| Model | Validation AP | Test AP | Validation false-answer rate | Test false-answer rate | Deployable |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for name, result in report["models"].items():
        if result is None:
            continue
        val = result["score_diagnostics"]["validation"]["average_precision"]
        test = result["score_diagnostics"]["test"]["average_precision"]
        val_split, test_split = result["splits"]["validation"], result["splits"]["test"]
        vf = val_split["false_answer_rate"] if val_split else None
        tf = test_split["false_answer_rate"] if test_split else None
        summary.append(f"| {name} | {val:.6f} | {test:.6f} | {vf if vf is not None else 'n/a'} | "
                       f"{tf if tf is not None else 'n/a'} | {result['deployment_ready']} |")
    (report_dir / "lightgbm-answer-quality-summary.md").write_text(
        "\n".join(summary) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("Training/evaluation finished. A failed calibration is reported, not silently deployed.")


if __name__ == "__main__":
    main()
