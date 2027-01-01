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
TRAINING_PLAN = "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v6"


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


def select_unseen_bootstrap_rows(rows, bootstrap_rows, bootstrap_hash, trained_hashes):
    """Add each immutable bootstrap dataset version to training exactly once."""
    if not bootstrap_hash:
        return rows, list(trained_hashes), 0
    hashes = list(trained_hashes)
    if bootstrap_hash in hashes:
        return rows, hashes, 0
    if any(row["split"] != "train" for row in bootstrap_rows):
        raise ValueError("bootstrap dataset may contain training rows only")
    hashes.append(bootstrap_hash)
    return rows + bootstrap_rows, hashes, len(bootstrap_rows)

def select_replay_rows(rows, seed, fraction=1.0):
    """Select a deterministic, group-complete rehearsal sample; default to full history replay."""
    if not 0 < fraction <= 1:
        raise ValueError("replay fraction must be in (0, 1]")
    grouped = {}
    for row in rows:
        if row["split"] != "train":
            raise ValueError("replay buffer may contain training rows only")
        grouped.setdefault(row["case_id"], []).append(row)
    by_answerability = {True: [], False: []}
    for case_id, group_rows in grouped.items():
        answerable_values = {bool(row["answerable"]) for row in group_rows}
        if len(answerable_values) != 1:
            raise ValueError("answerability label differs within a replay group")
        by_answerability[answerable_values.pop()].append(case_id)
    selected = set()
    for answerable, case_ids in by_answerability.items():
        if not case_ids:
            continue
        count = max(1, int(np.ceil(len(case_ids) * fraction)))
        ordered = sorted(
            case_ids,
            key=lambda case_id: hashlib.sha256(
                f"{seed}:{int(answerable)}:{case_id}".encode("utf-8")).hexdigest())
        selected.update(ordered[:count])
    return [row for row in rows if row["case_id"] in selected]


def deduplicate_rows(rows):
    unique = []
    seen = set()
    for row in rows:
        key = (row["case_id"], row["query"], row["text"], int(row["label"]),
               bool(row["answerable"]), row["split"])
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def validate_resume_checkpoint(state):
    """Validate structural compatibility, allowing the known v1 checkpoint as a warm start."""
    classifier = state.get("classifier")
    booster = getattr(classifier, "booster_", None)
    if (state.get("version") != CHECKPOINT_VERSION or
            state.get("family") != "lightgbm_direct_answer" or
            state.get("classifier_type") != "lightgbm" or
            state.get("model") != MODEL or
            state.get("embedding_dimension") != DIM or
            state.get("feature_dimension") != FEATURE_DIM or
            not callable(getattr(classifier, "predict_proba", None)) or
            booster is None or booster.num_feature() != FEATURE_DIM or
            booster.num_trees() < 1 or
            booster.params.get("objective") != "binary"):
        raise ValueError("persistent checkpoint failed structural/model compatibility checks")
    plan = state.get("training_plan")
    if plan == TRAINING_PLAN:
        return "same_plan_resume"
    if plan in ("direct-answer-lightgbm-frozen-e5-v1",
                "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v3",
                "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v4",
                "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v5"):
        return "legacy_checkpoint_warm_start"
    raise ValueError(f"unsupported checkpoint training plan: {plan!r}")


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


def group_outcomes(rows, predicted):
    cases = {}
    for row, accepted in zip(rows, predicted):
        case = cases.setdefault(row["case_id"], {
            "answerable": bool(row["answerable"]), "accepted_any": False,
            "accepted_positive": False})
        if case["answerable"] != bool(row["answerable"]):
            raise ValueError("answerability label differs within a question group")
        case["accepted_any"] = case["accepted_any"] or bool(accepted)
        case["accepted_positive"] = case["accepted_positive"] or bool(accepted and row["label"] == 1)

    answerable = [v for v in cases.values() if v["answerable"]]
    unanswerable = [v for v in cases.values() if not v["answerable"]]
    correct = sum(v["accepted_positive"] for v in answerable)
    wrong = sum(v["accepted_any"] and not v["accepted_positive"] for v in cases.values())
    abstained = sum(not v["accepted_any"] for v in answerable)
    correct_abstentions = sum(not v["accepted_any"] for v in unanswerable)
    answered = sum(v["accepted_any"] for v in cases.values())
    return {
        "query_groups": len(cases), "answerable_groups": len(answerable),
        "unanswerable_groups": len(unanswerable),
        "correct_answer_groups": int(correct), "wrong_answer_groups": int(wrong),
        "false_abstention_groups": int(abstained),
        "correct_abstention_groups": int(correct_abstentions),
        "answered_groups": int(answered),
        "group_precision": correct / answered if answered else 0.0,
        "false_abstention_rate": abstained / len(answerable) if answerable else None,
        "false_answer_rate": sum(v["accepted_any"] for v in unanswerable) / len(unanswerable)
            if unanswerable else None,
    }


def asymmetric_group_cost(metrics, false_abstention_cost, wrong_answer_cost):
    return (false_abstention_cost * metrics["false_abstention_groups"] +
            wrong_answer_cost * metrics["wrong_answer_groups"])


def choose_cost_threshold(rows, scores, target_precision, false_abstention_cost, wrong_answer_cost):
    options = []
    for cutoff in sorted(set([0.0, 1.000001] + scores.tolist())):
        metrics = group_outcomes(rows, scores >= cutoff)
        if metrics["answered_groups"] and (
            target_precision is None or metrics["group_precision"] >= target_precision
        ):
            cost = asymmetric_group_cost(metrics, false_abstention_cost, wrong_answer_cost)
            options.append((cost, -metrics["correct_answer_groups"], -float(cutoff), float(cutoff)))
    return min(options)[3] if options else None


def build_group_cost_weights(rows, false_abstention_cost, wrong_answer_cost, positive_multiplier,
                             group_multipliers=None):
    groups = {}
    for index, row in enumerate(rows):
        group = groups.setdefault(row["case_id"], {"answerable": bool(row["answerable"]),
                                                   "positive": [], "negative": []})
        if group["answerable"] != bool(row["answerable"]):
            raise ValueError("answerability label differs within a question group")
        group["positive" if row["label"] == 1 else "negative"].append(index)

    weights = np.zeros(len(rows), dtype=np.float64)
    for group in groups.values():
        positives, negatives = group["positive"], group["negative"]
        if positives:
            mass = false_abstention_cost * positive_multiplier
            weights[positives] = mass / len(positives)
        if group["answerable"] and not positives:
            raise ValueError("answerable question group has no positive evidence candidate")
        if not group["answerable"] and positives:
            raise ValueError("unanswerable question group contains positive evidence")
        if negatives:
            weights[negatives] = wrong_answer_cost / len(negatives)
    if group_multipliers:
        for case_id, group in groups.items():
            multiplier = float(group_multipliers.get(case_id, 1.0))
            if not np.isfinite(multiplier) or multiplier <= 0:
                raise ValueError("invalid per-group training multiplier")
            row_indices = group["positive"] + group["negative"]
            weights[row_indices] *= multiplier
    if not np.isfinite(weights).all() or np.any(weights <= 0):
        raise ValueError("invalid group-cost training weights")
    weights /= weights.mean()
    return weights.astype(np.float32)


def bootstrap_group_multipliers(rows, false_abstention_cost, wrong_answer_cost,
                                positive_multiplier, base_mass_fraction=0.10):
    """Cap total curated-group weight relative to the base replay groups."""
    if not 0 < base_mass_fraction <= 1:
        raise ValueError("base mass fraction must be in (0, 1]")
    sources = {}
    answerability = {}
    for row in rows:
        source = row.get("_training_source", "base")
        case_id = row["case_id"]
        sources.setdefault(case_id, source)
        answerability.setdefault(case_id, bool(row["answerable"]))
        if sources[case_id] != source or answerability[case_id] != bool(row["answerable"]):
            raise ValueError("training source/answerability differs within a question group")
    def group_mass(case_id):
        return (false_abstention_cost * positive_multiplier if answerability[case_id] else 0.0) + wrong_answer_cost
    base_mass = sum(group_mass(case_id) for case_id, source in sources.items() if source == "base")
    bootstrap_mass = sum(group_mass(case_id) for case_id, source in sources.items()
                         if source == "bootstrap")
    if not base_mass or not bootstrap_mass:
        return {case_id: 1.0 for case_id in sources}
    bootstrap_multiplier = base_mass_fraction * base_mass / bootstrap_mass
    return {case_id: (bootstrap_multiplier if source == "bootstrap" else 1.0)
            for case_id, source in sources.items()}


def choose_diagnostic_threshold(y, scores):
    options = []
    for cutoff in sorted(set(scores.tolist()), reverse=True):
        predicted = scores >= cutoff
        if predicted.any():
            options.append((precision_score(y, predicted, zero_division=0),
                            recall_score(y, predicted, zero_division=0), float(cutoff)))
    return max(options)[2] if options else None


def validation_average_precision_metric(y_true, y_pred):
    """Candidate-level AP diagnostic retained for compatibility and focused tests."""
    labels = np.asarray(y_true, dtype=np.int64)
    scores = np.asarray(y_pred, dtype=np.float64)
    if labels.ndim != 1 or scores.shape != labels.shape or not np.isfinite(scores).all():
        raise ValueError("invalid validation labels or prediction scores")
    value = float(average_precision_score(labels, scores)) if np.any(labels == 1) else 0.0
    return "validation_average_precision", value, True


def group_average_precision(rows, scores):
    """Average precision after reducing candidate scores to one max score per question."""
    scores = np.asarray(scores, dtype=np.float64)
    if scores.ndim != 1 or len(scores) != len(rows) or not np.isfinite(scores).all():
        raise ValueError("invalid group-AP rows or prediction scores")
    group_scores = {}
    group_labels = {}
    for row, score in zip(rows, scores):
        case_id = row["case_id"]
        answerable = bool(row["answerable"])
        if case_id in group_labels and group_labels[case_id] != answerable:
            raise ValueError("answerability label differs within a question group")
        group_labels[case_id] = answerable
        group_scores[case_id] = max(group_scores.get(case_id, -np.inf), float(score))
    labels = np.asarray([int(group_labels[key]) for key in group_scores], dtype=np.int64)
    values = np.asarray([group_scores[key] for key in group_scores], dtype=np.float64)
    return float(average_precision_score(labels, values)) if np.any(labels == 1) else 0.0


def make_group_average_precision_metric(validation_rows):
    """LightGBM metric aligned with the product decision unit: one result per question."""
    def metric(y_true, y_pred):
        del y_true
        return "validation_group_average_precision", group_average_precision(
            validation_rows, np.asarray(y_pred, dtype=np.float64)), True
    return metric


def candidate_improves_baseline(baseline_score, candidate_score, min_delta=1e-12):
    """Reject resumed boosters that do not strictly improve held-out group ranking."""
    if baseline_score is None:
        return True
    return float(candidate_score) > float(baseline_score) + float(min_delta)


def committed_bootstrap_history(previous_state, candidate_accepted, trained_hashes, next_replay_rows):
    """Only mark new bootstrap data as consumed when its candidate model is accepted."""
    if candidate_accepted:
        return list(trained_hashes), list(next_replay_rows)
    previous_state = previous_state or {}
    return (list(previous_state.get("bootstrap_dataset_hashes", [])),
            list(previous_state.get("bootstrap_replay_rows", [])))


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


def evaluate(rows, y, scores, threshold, false_abstention_cost, wrong_answer_cost):
    predicted = (scores >= threshold).astype(np.int64)
    tn, fp, fn, tp = confusion_matrix(y, predicted, labels=[0, 1]).ravel()
    groups = group_outcomes(rows, predicted)
    return {
        "candidate_count": len(rows),
        "candidate_precision": float(precision_score(y, predicted, zero_division=0)),
        "candidate_recall": float(recall_score(y, predicted, zero_division=0)),
        "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
        **groups,
        "asymmetric_group_cost": asymmetric_group_cost(
            groups, false_abstention_cost, wrong_answer_cost),
        "false_abstention_cost": false_abstention_cost,
        "wrong_answer_cost": wrong_answer_cost,
    }


def evaluate_model(rows_by_split, indices, y, scores, target_precision,
                   false_abstention_cost, wrong_answer_cost):
    validation_rows = rows_by_split["validation"]
    validation_scores = scores["validation"]
    threshold = choose_cost_threshold(
        validation_rows, validation_scores, target_precision,
        false_abstention_cost, wrong_answer_cost)
    diagnostic = choose_cost_threshold(
        validation_rows, validation_scores, None,
        false_abstention_cost, wrong_answer_cost)
    operating = threshold if threshold is not None else diagnostic
    return {
        "deployment_ready": threshold is not None,
        "threshold": threshold,
        "diagnostic_threshold": diagnostic,
        "operating_threshold": operating,
        "operating_threshold_kind": "deployment" if threshold is not None else "diagnostic_only",
        "threshold_selection": "minimum question-level asymmetric cost subject to group precision",
        "score_diagnostics": {s: score_diagnostics(y[indices[s]], scores[s])
                              for s in ("train", "validation", "test")},
        "group_average_precision": {
            s: group_average_precision(rows_by_split[s], scores[s])
            for s in ("train", "validation", "test")
        },
        "splits": {s: evaluate(rows_by_split[s], y[indices[s]], scores[s], operating,
                               false_abstention_cost, wrong_answer_cost)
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
    parser.add_argument("--positive-weight", type=float, default=2.0,
                        help="additional multiplier for positive evidence within each question group")
    parser.add_argument("--false-abstention-cost", type=float, default=6.0)
    parser.add_argument("--wrong-answer-cost", type=float, default=10.0)
    parser.add_argument("--n-estimators", type=int, default=600)
    parser.add_argument("--comparison-checkpoint", default="")
    parser.add_argument("--bootstrap-dataset", action="append", default=[],
                        help="immutable curated training dataset; may be supplied multiple times")
    parser.add_argument("--init-checkpoint", default="")
    args = parser.parse_args()
    if (not .5 <= args.target_precision < 1 or args.positive_weight < 1 or
            args.false_abstention_cost <= 0 or args.wrong_answer_cost <= 0):
        raise ValueError("invalid training configuration")
    if not 50 <= args.n_estimators <= 2000:
        raise ValueError("n_estimators must be between 50 and 2000")

    base_rows = load_examples(args.dataset)
    base_dataset_hash = hashlib.sha256(Path(args.dataset).read_bytes()).hexdigest()
    base_train_rows = [dict(row, _training_source="base")
                       for row in base_rows if row["split"] == "train"]
    base_train_count = len(base_train_rows)
    base_eval_rows = [row for row in base_rows if row["split"] != "train"]
    previous_state = joblib.load(args.init_checkpoint) if args.init_checkpoint else None
    resume_mode = validate_resume_checkpoint(previous_state) if previous_state else "fresh"
    if previous_state and previous_state.get("dataset_sha256") != base_dataset_hash:
        raise ValueError("base dataset hash differs from the checkpoint; refusing an unsafe continuation")
    previous_tree_count = (
        int(previous_state["classifier"].booster_.num_trees()) if previous_state else 0)
    # Rehearse the complete immutable base training set on every continuation.
    # A 10% replay slice made the bootstrap cap effectively ~1% of the full base
    # training mass and could let the new fit drift away from the original objective.
    base_replay_rows = (
        select_replay_rows(base_train_rows, args.seed + previous_tree_count, fraction=1.0)
        if previous_state else base_train_rows)
    rows = base_eval_rows + base_replay_rows
    previous_replay_rows = [
        dict(row, _training_source="bootstrap")
        for row in (previous_state or {}).get("bootstrap_replay_rows", [])
    ]
    if any(row.get("split") != "train" for row in previous_replay_rows):
        raise ValueError("checkpoint replay buffer contains non-training rows")
    rows.extend(previous_replay_rows)
    trained_bootstrap_hashes = list((previous_state or {}).get("bootstrap_dataset_hashes", []))
    new_bootstrap_rows = []
    new_bootstrap_count = 0
    bootstrap_quarantined_count = 0
    bootstrap_approved_count = 0
    for bootstrap_path in args.bootstrap_dataset:
        raw_bootstrap_rows = load_examples(bootstrap_path)
        if any(row["split"] != "train" for row in raw_bootstrap_rows):
            raise ValueError("bootstrap dataset may contain training rows only")
        # Only rows explicitly marked approved/verified by the dataset review are admitted.
        # Pending-review rows remain in source files but are excluded from training.
        bootstrap_rows = [
            dict(row, _training_source="bootstrap")
            for row in raw_bootstrap_rows
            if row.get("review_status") in ("human-reviewed-approved", "verified", "source-human-labelled")
        ]
        bootstrap_quarantined_count += len(raw_bootstrap_rows) - len(bootstrap_rows)
        bootstrap_approved_count += len(bootstrap_rows)
        if not bootstrap_rows:
            continue
        bootstrap_hash = hashlib.sha256(Path(bootstrap_path).read_bytes()).hexdigest()
        rows, trained_bootstrap_hashes, added = select_unseen_bootstrap_rows(
            rows, bootstrap_rows, bootstrap_hash, trained_bootstrap_hashes)
        if added:
            new_bootstrap_rows.extend(bootstrap_rows)
        new_bootstrap_count += added
    new_replay_rows = select_replay_rows(new_bootstrap_rows, args.seed)
    next_replay_buffer = deduplicate_rows(previous_replay_rows + new_replay_rows)
    rows = deduplicate_rows(rows)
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

    dataset_hash = base_dataset_hash
    selected = groups["train"] + groups["validation"] + groups["test"]
    unique_texts = list(dict.fromkeys(
        value for row in selected for value in ("query: " + row["query"], "passage: " + row["text"])))
    vector_map = dict(zip(unique_texts, embed(unique_texts, args.embedding_url)))
    x, y = features(selected, vector_map)
    indices = {s: np.asarray([i for i, r in enumerate(selected) if r["split"] == s], dtype=np.int64)
               for s in groups}

    train_indices = indices["train"]
    train_y = y[train_indices]
    train_rows = groups["train"]
    group_multipliers = bootstrap_group_multipliers(
        train_rows, args.false_abstention_cost, args.wrong_answer_cost,
        args.positive_weight, base_mass_fraction=0.10)
    sample_weights = build_group_cost_weights(
        train_rows, args.false_abstention_cost, args.wrong_answer_cost, args.positive_weight,
        group_multipliers=group_multipliers)

    classifier = lgb.LGBMClassifier(
        objective="binary", metric="None", n_estimators=args.n_estimators, learning_rate=.025,
        num_leaves=15, max_depth=5, min_child_samples=35,
        subsample=.85, subsample_freq=1, colsample_bytree=.75,
        reg_alpha=1.0, reg_lambda=5.0, max_bin=127, n_jobs=2,
        random_state=args.seed, deterministic=True, force_col_wise=True, verbosity=-1)
    validation_weights = build_group_cost_weights(
        groups["validation"], args.false_abstention_cost,
        args.wrong_answer_cost, args.positive_weight)
    previous_classifier = previous_state["classifier"] if previous_state else None
    baseline_group_ap = None
    if previous_classifier is not None:
        baseline_validation_scores = previous_classifier.predict_proba(
            x[indices["validation"]])[:, 1]
        baseline_group_ap = group_average_precision(
            groups["validation"], baseline_validation_scores)

    if previous_state:
        fit_kwargs = {"init_model": previous_classifier.booster_}
    else:
        fit_kwargs = {}
    classifier.fit(
        x[train_indices], train_y, sample_weight=sample_weights,
        eval_set=[(x[indices["validation"]], y[indices["validation"]])],
        eval_sample_weight=[validation_weights],
        eval_metric=make_group_average_precision_metric(groups["validation"]),
        callbacks=[lgb.early_stopping(200, first_metric_only=True, verbose=False), lgb.log_evaluation(50)],
        **fit_kwargs)

    candidate_tree_count = int(classifier.booster_.num_trees())
    candidate_iteration_count = int(classifier.booster_.current_iteration())
    candidate_best_iteration = int(classifier.best_iteration_ or candidate_iteration_count)
    if candidate_best_iteration > candidate_iteration_count:
        raise RuntimeError("LightGBM best_iteration exceeds the actual booster iteration count")
    candidate_validation_scores = classifier.predict_proba(
        x[indices["validation"]], num_iteration=candidate_best_iteration)[:, 1]
    candidate_group_ap = group_average_precision(
        groups["validation"], candidate_validation_scores)
    accepted_candidate = candidate_improves_baseline(baseline_group_ap, candidate_group_ap)

    # A non-improving attempt must not consume bootstrap hashes or replace the
    # checkpoint. Keep the prior classifier and rehearsal buffer intact.
    selected_classifier = classifier if accepted_candidate else previous_classifier
    if selected_classifier is None:
        raise RuntimeError("fresh training did not produce a classifier")
    total_tree_count = int(selected_classifier.booster_.num_trees())
    total_iteration_count = int(selected_classifier.booster_.current_iteration())
    added_tree_count = total_tree_count - previous_tree_count if accepted_candidate else 0
    if added_tree_count < 0:
        raise RuntimeError("continued LightGBM booster lost trees from its checkpoint")
    best_iteration = (candidate_best_iteration if accepted_candidate else
                      int((previous_state or {}).get("best_iteration") or previous_tree_count or total_iteration_count))
    model_scores = {s: selected_classifier.predict_proba(
                        x[indices[s]], num_iteration=best_iteration)[:, 1]
                    for s in ("train", "validation", "test")}
    lightgbm_result = evaluate_model(
        groups, indices, y, model_scores, args.target_precision,
        args.false_abstention_cost, args.wrong_answer_cost)
    cosine_scores = {s: x[indices[s], -1].astype(np.float64) for s in groups}
    cosine_result = evaluate_model(
        groups, indices, y, cosine_scores, args.target_precision,
        args.false_abstention_cost, args.wrong_answer_cost)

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
            **evaluate_model(
                groups, indices, y, old_scores, args.target_precision,
                args.false_abstention_cost, args.wrong_answer_cost),
        }

    ready = lightgbm_result["deployment_ready"]
    committed_bootstrap_hashes, committed_replay_buffer = committed_bootstrap_history(
        previous_state, accepted_candidate, trained_bootstrap_hashes, next_replay_buffer)
    run_status = ("no_improvement" if previous_state and not accepted_candidate else
                  ("complete" if ready else "calibration_failed"))
    state = {
        "version": CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
        "classifier_type": "lightgbm", "model": MODEL, "embedding_dimension": DIM,
        "feature_dimension": FEATURE_DIM, "classifier": selected_classifier,
        "best_iteration": best_iteration, "seed": args.seed, "training_plan": TRAINING_PLAN,
        "early_stopping_metric": "validation_group_average_precision",
        "early_stopping_rounds": 200,
        "training_objective": "question-level asymmetric answer/abstention cost with a group-precision floor",
        "false_abstention_cost": args.false_abstention_cost,
        "wrong_answer_cost": args.wrong_answer_cost,
        "positive_weight": args.positive_weight,
        "target_group_precision": args.target_precision,
        "dataset_sha256": dataset_hash, "bootstrap_dataset_hashes": committed_bootstrap_hashes,
        "bootstrap_new_rows_this_run": new_bootstrap_count if accepted_candidate else 0,
        "bootstrap_replay_rows": committed_replay_buffer,
        "bootstrap_replay_fraction": 1.0,
        "bootstrap_group_weight_fraction_of_base": 0.10,
        "bootstrap_group_weight_multiplier": (
            float(next((value for value in group_multipliers.values() if value != 1.0), 1.0))),
        "bootstrap_replay_rows_used_this_run": len(previous_replay_rows),
        "bootstrap_replay_rows_saved_for_next_run": len(committed_replay_buffer),
        "resume_mode": resume_mode,
        "previous_tree_count": previous_tree_count,
        "new_tree_count": added_tree_count,
        "candidate_new_tree_count": candidate_tree_count - previous_tree_count,
        "candidate_group_average_precision": candidate_group_ap,
        "baseline_group_average_precision": baseline_group_ap,
        "candidate_accepted": accepted_candidate,
        "total_tree_count": total_tree_count,
        "total_iteration_count": total_iteration_count,
        "base_dataset_replayed": bool(previous_state),
        "base_train_rows_available": base_train_count,
        "base_train_rows_used_this_run": len(base_replay_rows),
        "base_train_rows_replayed": len(base_replay_rows) if previous_state else 0,
        "base_train_replay_fraction": (len(base_replay_rows) / base_train_count
                                       if base_train_count else 0.0),
        "bootstrap_approved_rows_available": bootstrap_approved_count,
        "bootstrap_quarantined_rows_this_run": bootstrap_quarantined_count,
        "continued_from_checkpoint": bool(previous_state),
        "deployment_threshold": lightgbm_result["threshold"],
        "phase": "complete" if ready else "calibration_failed",
        "status": run_status, "fitted": True,
    }
    atomic_dump(state, args.checkpoint_out)

    report = {
        "metadata": {
            "status": state["status"], "deployment_ready": ready, "model": MODEL,
            "candidate_accepted": accepted_candidate,
            "baseline_validation_group_ap": baseline_group_ap,
            "candidate_validation_group_ap": candidate_group_ap,
            "classifier_family": "LightGBM", "embedding_model_frozen": True,
            "embedding_dimension": DIM, "feature_dimension": FEATURE_DIM,
            "best_iteration": best_iteration, "requested_additional_estimators": args.n_estimators,
            "candidate_best_iteration": candidate_best_iteration,
            "candidate_new_tree_count": candidate_tree_count - previous_tree_count,
            "requested_total_tree_cap": previous_tree_count + args.n_estimators,
            "tree_target_reached": total_tree_count >= previous_tree_count + args.n_estimators,
            "early_stopping_metric": "validation_group_average_precision",
            "training_group_weighting": "bootstrap_total_group_mass_capped_at_10_percent_of_base_replay_group_mass",
            "bootstrap_group_weight_fraction_of_base": 0.10,
            "bootstrap_group_weight_multiplier": (
                float(next((value for value in group_multipliers.values() if value != 1.0), 1.0))),
            "group_average_precision": lightgbm_result["group_average_precision"],
            "previous_tree_count": previous_tree_count, "new_tree_count": added_tree_count,
            "total_tree_count": total_tree_count, "total_iteration_count": total_iteration_count,
            "resume_mode": resume_mode, "base_dataset_replayed": bool(previous_state),
            "base_train_rows_available": base_train_count,
            "base_train_rows_used_this_run": len(base_replay_rows),
            "base_train_rows_replayed": len(base_replay_rows) if previous_state else 0,
            "base_train_replay_fraction": (len(base_replay_rows) / base_train_count
                                           if base_train_count else 0.0),
            "bootstrap_replay_rows_used_this_run": len(previous_replay_rows),
            "bootstrap_replay_groups_used_this_run": len({row["case_id"] for row in previous_replay_rows}),
            "bootstrap_replay_rows_saved_for_next_run": len(committed_replay_buffer),
            "bootstrap_replay_groups_saved_for_next_run": len({row["case_id"] for row in committed_replay_buffer}),
            "target_precision": args.target_precision, "positive_weight": args.positive_weight,
            "false_abstention_cost": args.false_abstention_cost,
            "wrong_answer_cost": args.wrong_answer_cost,
            "bootstrap_new_rows_this_run": new_bootstrap_count,
            "bootstrap_new_rows_committed": new_bootstrap_count if accepted_candidate else 0,
            "bootstrap_versions_committed": len(committed_bootstrap_hashes),
            "bootstrap_approved_rows_available": bootstrap_approved_count,
            "bootstrap_quarantined_rows_this_run": bootstrap_quarantined_count,
            "bootstrap_versions_trained": len(committed_bootstrap_hashes),
            "continued_from_checkpoint": bool(previous_state),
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
        f"- Best iteration: {best_iteration}",
        f"- Baseline validation group AP: {baseline_group_ap if baseline_group_ap is not None else 'n/a'}",
        f"- Candidate validation group AP: {candidate_group_ap}",
        f"- Candidate accepted: {accepted_candidate}",
        f"- Trees: previous={previous_tree_count}, added={added_tree_count}, total={total_tree_count}, requested cap={previous_tree_count + args.n_estimators}",
        "- Early-stopping metric: validation group average precision (200-round patience)",
        f"- Resume mode: {resume_mode}",
        f"- Bootstrap: attempted new rows={new_bootstrap_count}, committed new rows={new_bootstrap_count if accepted_candidate else 0}, replay rows used={len(previous_replay_rows)}, saved for next run={len(committed_replay_buffer)}",
        f"- Question-level costs: false abstention={args.false_abstention_cost}, wrong answer={args.wrong_answer_cost}",
        f"- Minimum validation group precision: {args.target_precision:.2f}",
        f"- Dataset SHA-256: {dataset_hash}", "",
        "| Model | Validation AP | Test AP | Validation group precision | Validation false abstention | Test false-answer rate | Deployable |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, result in report["models"].items():
        if result is None:
            continue
        val = result["score_diagnostics"]["validation"]["average_precision"]
        test = result["score_diagnostics"]["test"]["average_precision"]
        val_split, test_split = result["splits"]["validation"], result["splits"]["test"]
        vp = val_split["group_precision"] if val_split else None
        va = val_split["false_abstention_rate"] if val_split else None
        tf = test_split["false_answer_rate"] if test_split else None
        summary.append(f"| {name} | {val:.6f} | {test:.6f} | "
                       f"{vp if vp is not None else 'n/a'} | {va if va is not None else 'n/a'} | "
                       f"{tf if tf is not None else 'n/a'} | {result['deployment_ready']} |")
    (report_dir / "lightgbm-answer-quality-summary.md").write_text(
        "\n".join(summary) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("Training/evaluation finished. A failed calibration is reported, not silently deployed.")


if __name__ == "__main__":
    main()
