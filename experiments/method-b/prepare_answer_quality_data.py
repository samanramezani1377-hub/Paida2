import argparse
import hashlib
import json
import random
import re
from collections import Counter
from pathlib import Path

from datasets import load_dataset

DATASET_ID = "safora/PersianSciQA-Extractive"
DATASET_REVISION = "8941eee"
SPLITS = ("train", "validation", "test")
OMIT_EVIDENCE_RATE = 0.35
MIN_CANDIDATES = 5
MAX_CANDIDATES = 13
MAX_POSITIVE_CANDIDATES = 6
# Bound the per-question negative search independently of corpus size.
DISTRACTOR_SAMPLE_SIZE = 64
MAX_SAME_DOCUMENT_NEGATIVES = 4
MAX_HARD_RETRIEVAL_NEGATIVES = 3


def norm(value):
    table = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹يك", "01234567890123456789یک")
    return " ".join(re.findall(r"[\w]+", str(value).translate(table).lower().replace("\u200c", " "), flags=re.UNICODE))


def split_sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?؟؛])\s+|[\r\n]+", text) if s.strip()]


def chunks(context):
    sentences = split_sentences(context)
    if len(sentences) < 2 and 25 <= len(context) <= 650:
        sentences = [context]
    values = []
    for size in (2, 3):
        for start in range(0, len(sentences), size):
            text = " ".join(sentences[start:start + size]).strip()
            if 25 <= len(text) <= 650:
                values.append(text)
    seen = set()
    result = []
    for value in values:
        key = norm(value)
        if key and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def contains_answer(text, answer):
    a, t = norm(answer), norm(text)
    return bool(a and (" " + a + " ") in (" " + t + " "))


def stable_id(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).hexdigest()[:20]


def sample_distractors(passage_pool, item, rng, sample_size=DISTRACTOR_SAMPLE_SIZE):
    """Inspect at most sample_size randomly selected corpus passages."""
    if sample_size < 1:
        raise ValueError("sample_size must be positive")
    if not passage_pool:
        return [], 0
    sampled = rng.sample(passage_pool, min(sample_size, len(passage_pool)))
    query_terms = set(norm(item["question"]).split())
    scored = []
    for entry in sampled:
        if entry["doc_id"] == item["doc_id"]:
            continue
        passage = entry["text"]
        if item["answerable"] and contains_answer(passage, item["answer"]):
            continue
        overlap = len(query_terms & set(norm(passage).split()))
        scored.append((overlap, passage, entry["doc_id"]))
    # Shuffle first to randomize ties while retaining deterministic seeded output.
    rng.shuffle(scored)
    scored.sort(key=lambda value: value[0])
    return scored, len(sampled)


def select_negative_candidates(same_document_passages, same_document_doc_id, scored_distractors, slots, rng):
    """Prefer same-document near misses and high-overlap retrieval negatives, then random distractors."""
    if slots <= 0:
        return []
    same_pool = list(dict.fromkeys(same_document_passages))
    same_count = min(len(same_pool), MAX_SAME_DOCUMENT_NEGATIVES, max(1, (slots + 1) // 2))
    selected_same = rng.sample(same_pool, same_count) if same_count else []
    selected = [
        {"text": passage, "label": 0, "doc_id": same_document_doc_id, "kind": "same_document_near_miss"}
        for passage in selected_same
    ]
    seen = {norm(row["text"]) for row in selected}
    remaining_slots = slots - len(selected)

    ranked = sorted(scored_distractors, key=lambda value: (value[0], value[1]), reverse=True)
    eligible = [entry for entry in ranked if norm(entry[1]) and norm(entry[1]) not in seen]
    hard_count = min(MAX_HARD_RETRIEVAL_NEGATIVES, remaining_slots, len(eligible))
    hard = eligible[:hard_count]
    for _, passage, doc_id in hard:
        selected.append({"text": passage, "label": 0, "doc_id": doc_id, "kind": "hard_retrieval_distractor"})
        seen.add(norm(passage))
    remaining_slots = slots - len(selected)

    random_pool = [entry for entry in eligible[hard_count:] if norm(entry[1]) not in seen]
    random_count = min(remaining_slots, len(random_pool))
    random_entries = rng.sample(random_pool, random_count) if random_count else []
    for _, passage, doc_id in random_entries:
        selected.append({"text": passage, "label": 0, "doc_id": doc_id, "kind": "retrieval_distractor"})
        seen.add(norm(passage))
    remaining_slots = slots - len(selected)

    if remaining_slots:
        leftover_same = [passage for passage in same_pool if norm(passage) not in seen]
        for passage in rng.sample(leftover_same, min(remaining_slots, len(leftover_same))):
            selected.append({"text": passage, "label": 0, "doc_id": same_document_doc_id, "kind": "same_document_near_miss"})
            seen.add(norm(passage))
        remaining_slots = slots - len(selected)
    if remaining_slots:
        leftover_retrieval = [entry for entry in random_pool if norm(entry[1]) not in seen]
        for _, passage, doc_id in rng.sample(leftover_retrieval, min(remaining_slots, len(leftover_retrieval))):
            selected.append({"text": passage, "label": 0, "doc_id": doc_id, "kind": "retrieval_distractor"})
            seen.add(norm(passage))
    return selected[:slots]


def build(output, seed):
    ds = load_dataset(DATASET_ID, revision=DATASET_REVISION)
    if not set(SPLITS).issubset(ds.keys()):
        raise ValueError("PersianSciQA dataset must expose train, validation and test splits")
    rng = random.Random(seed)
    output_rows = []
    stats = Counter()
    for split in SPLITS:
        source_rows = []
        pool = []
        for row in ds[split]:
            question = str(row.get("question", "")).strip()
            context = str(row.get("context", "")).strip()
            answer = str(row.get("model_answer", "")).strip()
            answerable = bool(row.get("is_answerable", False))
            pieces = chunks(context)
            if not question or not pieces:
                stats[split + "_invalid_source_rows"] += 1
                continue
            doc_id = stable_id(DATASET_ID, norm(context))
            item = {"question": question, "answer": answer, "answerable": answerable,
                    "context": context, "doc_id": doc_id, "chunks": pieces}
            source_rows.append(item)
            pool.append(item)

        # Flatten once; sampling this compact pool is bounded per question.
        passage_pool = [
            {"text": passage, "doc_id": item["doc_id"]}
            for item in pool for passage in item["chunks"]
        ]
        for item in source_rows:
            positives = [p for p in item["chunks"] if item["answerable"] and contains_answer(p, item["answer"])]
            if item["answerable"] and not positives:
                stats[split + "_answer_not_verifiable_skipped"] += 1
                continue
            negatives = [p for p in item["chunks"] if p not in positives]
            hide_evidence = bool(positives and rng.random() < OMIT_EVIDENCE_RATE)
            visible_positive = [] if hide_evidence else positives
            if len(visible_positive) > MAX_POSITIVE_CANDIDATES:
                visible_positive = rng.sample(visible_positive, MAX_POSITIVE_CANDIDATES)
            candidates = [{"text": p, "label": 1, "doc_id": item["doc_id"], "kind": "answer_evidence"} for p in visible_positive]

            # Inspect a bounded random corpus sample, then retain hard lexical near-misses
            # as well as a random tail so training is not dominated by easy negatives.
            sampled, inspected = sample_distractors(passage_pool, item, rng)
            stats[split + "_distractor_passages_inspected"] += inspected
            desired = max(rng.randint(MIN_CANDIDATES, MAX_CANDIDATES), len(candidates) + 2)
            desired = min(desired, MAX_CANDIDATES)
            negative_slots = desired - len(candidates)
            selected_negatives = select_negative_candidates(negatives, item["doc_id"], sampled, negative_slots, rng)
            candidates.extend(selected_negatives)
            if len(candidates) < MIN_CANDIDATES:
                stats[split + "_small_bundle_skipped"] += 1
                continue
            rng.shuffle(candidates)
            case_id = stable_id(DATASET_ID, split, item["doc_id"], norm(item["question"]))
            group_answerable = any(candidate["label"] == 1 for candidate in candidates)
            for index, candidate in enumerate(candidates):
                output_rows.append({
                    "case_id": case_id, "query": item["question"], "text": candidate["text"],
                    "label": int(candidate["label"]), "answerable": group_answerable, "split": split,
                    "dataset": DATASET_ID, "source_doc_id": candidate["doc_id"],
                    "candidate_kind": candidate["kind"], "candidate_index": index
                })
                stats[split + "_" + candidate["kind"]] += 1
            stats[split + ("_answerable_groups" if group_answerable else "_unanswerable_groups")] += 1
            if hide_evidence:
                stats[split + "_synthetic_missing_evidence_groups"] += 1

    if not output_rows:
        raise ValueError("No candidates generated; check source schema and answer-span matching")
    for split in SPLITS:
        grouped_counts = Counter(row["case_id"] for row in output_rows if row["split"] == split)
        if any(count < MIN_CANDIDATES or count > MAX_CANDIDATES for count in grouped_counts.values()):
            raise ValueError(split + " contains a candidate bundle outside configured size limits")
        labels = {row["label"] for row in output_rows if row["split"] == split}
        if labels != {0, 1}:
            raise ValueError(split + " must contain both positive and negative candidates")
    out = Path(output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for row in output_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    manifest = {
        "dataset_id": DATASET_ID, "dataset_revision": DATASET_REVISION,
        "license": "CC-BY-SA-4.0", "seed": seed, "omit_evidence_rate": OMIT_EVIDENCE_RATE,
        "distractor_sample_size": DISTRACTOR_SAMPLE_SIZE,
        "max_same_document_negatives": MAX_SAME_DOCUMENT_NEGATIVES,
        "max_hard_retrieval_negatives": MAX_HARD_RETRIEVAL_NEGATIVES,
        "negative_selection": "same-document near misses + highest question-overlap retrieval negatives + random retrieval tail",
        "min_candidates_per_group": MIN_CANDIDATES,
        "max_candidates_per_group": MAX_CANDIDATES,
        "max_positive_candidates_per_group": MAX_POSITIVE_CANDIDATES,
        "candidate_rows": len(output_rows), "stats": dict(stats),
        "splits": {split: {
            "candidate_rows": sum(1 for row in output_rows if row["split"] == split),
            "positive": sum(1 for row in output_rows if row["split"] == split and row["label"] == 1),
            "negative": sum(1 for row in output_rows if row["split"] == split and row["label"] == 0),
            "answerable_groups": stats[split + "_answerable_groups"],
            "unanswerable_groups": stats[split + "_unanswerable_groups"],
            "synthetic_missing_evidence_groups": stats[split + "_synthetic_missing_evidence_groups"]
        } for split in SPLITS},
        "construction": "Multi-document bundles with deterministic bounded distractor sampling; answer evidence is hidden for a seeded random subset."
    }
    out.with_suffix(out.suffix + ".manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--seed", type=int, default=20261229)
    args = parser.parse_args()
    build(args.output, args.seed)
