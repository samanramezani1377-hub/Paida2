#!/usr/bin/env python3
"""Create deterministic fixed-input candidate pools without an index or database."""
import argparse
import hashlib
import json
import re
from pathlib import Path


def normalize(value):
    return " ".join(re.sub(r"[^\w]+", " ", value.casefold(), flags=re.UNICODE).split())


def page_text(page):
    return " ".join((page.get("title", ""), page.get("description", ""), page.get("body", "")))


def contains_expected(page, expected):
    text = f" {normalize(page_text(page))} "
    return any(
        normalize(item) and f" {normalize(item)} " in text
        for item in expected
    )


def stable_key(case_id, page):
    raw = f"{case_id}\0{page['url']}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_candidates(cases, max_pages=20):
    if max_pages < 2:
        raise ValueError("max_pages must be at least 2")

    corpus = []
    for owner in cases:
        for page in owner.get("pages", []):
            if not isinstance(page, dict) or not page.get("url"):
                raise ValueError(f"case {owner.get('id')} contains a page without a URL")
            corpus.append((owner, page))

    output = []
    for case in cases:
        own = list(case.get("pages", []))
        if not own:
            raise ValueError(f"case {case.get('id')} has no labelled evidence page")
        if len(own) > max_pages:
            raise ValueError(f"case {case.get('id')} has more than {max_pages} labelled pages")

        expected = list(case.get("accepted_answers", [])) + list(case.get("expected_facts", []))
        seen = {page["url"] for page in own}
        distractors = []
        for owner, page in corpus:
            if owner["id"] == case["id"] or page["url"] in seen:
                continue
            if case.get("answerable") and contains_expected(page, expected):
                continue
            seen.add(page["url"])
            distractors.append((owner, page))

        same_category = [item for item in distractors if item[0].get("category") == case.get("category")]
        other_category = [item for item in distractors if item[0].get("category") != case.get("category")]
        same_category.sort(key=lambda item: stable_key(case["id"], item[1]))
        other_category.sort(key=lambda item: stable_key(case["id"], item[1]))
        selected = own + [
            page for _, page in (same_category + other_category)[: max_pages - len(own)]
        ]
        selected.sort(key=lambda page: stable_key(case["id"], page))

        enriched = dict(case)
        enriched["pages"] = selected
        output.append(enriched)
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-pages", type=int, default=20)
    args = parser.parse_args()

    cases = [
        json.loads(line)
        for line in Path(args.input).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not cases:
        raise SystemExit("input dataset is empty")
    ids = [case.get("id") for case in cases]
    if len(set(ids)) != len(ids):
        raise SystemExit("input dataset contains duplicate case IDs")

    prepared = build_candidates(cases, args.max_pages)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(
        json.dumps(case, ensure_ascii=False, separators=(",", ":")) + "\n"
        for case in prepared
    )
    output.write_text(content, encoding="utf-8")
    counts = [len(case["pages"]) for case in prepared]
    print(json.dumps({
        "cases": len(prepared),
        "candidate_pages_min": min(counts),
        "candidate_pages_max": max(counts),
        "candidate_pages_total": sum(counts),
        "dataset_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "output": str(output),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
