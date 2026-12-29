"""Judge search results by their content, without a list of expected sites.

A multilingual reranking model reads each query with the title and start of
each returned page, and scores how well the page answers it (0 to 1). The
scores are a model's opinion: check them by eye before trusting a change that
rests on them. Reads report/results.json, writes judged/.
"""

import hashlib
import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

MODEL = "BAAI/bge-reranker-v2-m3"
RELEVANT = 0.5
TOP = 5
OUT = Path("judged")
# Keep in step with HOST_MARKS in src/spam.rs. The model reads only the words,
# so it rates a fluent page on a hijacked domain as relevant.
SPAM_HOST = re.compile(
    "backlink|1xbet|xborobet|shartbandi|onlinecasino|viagra|"
    "(?<!spe)(?<!so)(?<!commer)(?<!offi)(?<!finan)(?<!artifi)(?<!ra)(?<!provin)cialis|"
    "levitra|baclofen|cymbalta|tramadol|canadianpharm|withoutdoctor|withoutprescription"
)


def is_spam_url(url):
    return bool(SPAM_HOST.search(url.split("/")[2].lower() if "//" in url else ""))
# Queries likely to need current information. Freshness is audited separately
# from semantic relevance so the two signals are never conflated.
TIMELY = (
    "امروز", "فردا", "امشب", "دیشب", "این ماه", "ماه جاری", "اخبار",
    "قیمت", "نتایج", "نتیجه", "امسال", "جدید", "آخرین", "به‌روز", "به روز",
    "نرخ", "تقویم", "تعطیلی", "زنده", "پخش زنده", "ثبت نام", "ثبت‌نام",
    "مهلت", "کارنامه", "جدول", "کنکور", "آزمون", "امتحان", "انتخاب رشته",
)
YEAR_PATTERN = re.compile(r"(?<!\d)(13\d{2}|14\d{2}|19\d{2}|20\d{2})(?!\d)")
YEAR_CONTEXT = re.compile(r"(?:سال|سالِ)\s*(13\d{2}|14\d{2}|19\d{2}|20\d{2})")
GREGORIAN_YEAR = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
NUMERIC_DATE = re.compile(r"(?<!\d)(13\d{2}|14\d{2}|19\d{2}|20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
MONTHS = {"فروردین": 1, "اردیبهشت": 2, "خرداد": 3, "تیر": 4, "مرداد": 5, "شهریور": 6,
          "مهر": 7, "آبان": 8, "آذر": 9, "دی": 10, "بهمن": 11, "اسفند": 12}
MONTH_PATTERN = "|".join(MONTHS)
MONTH_DAY = re.compile(rf"(?<!\d)(\d{{1,2}})\s*({MONTH_PATTERN})(?:\s*(13\d{{2}}|14\d{{2}}|19\d{{2}}|20\d{{2}}))?(?!\d)")
DAY_MONTH = re.compile(rf"(?<!\d)({MONTH_PATTERN})\s*(\d{{1,2}})(?:\s*(13\d{{2}}|14\d{{2}}|19\d{{2}}|20\d{{2}}))?(?!\d)")
BARE_YEAR = re.compile(r"(?<!\d)(1[34]\d{2})(?!\d)(?!\s*(?:تومان|ریال|هزار|میلیون))")
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
FARVARDIN_1405 = 20533


def jalali_epoch_day(year, month, day):
    before_month = (month - 1) * 31 - max(month - 7, 0)
    return FARVARDIN_1405 + (year - 1405) * 1461 // 4 + before_month + day - 1


def explicit_year(value):
    year = int(value)
    if 1300 <= year <= 1499:
        return year
    if 1990 <= year <= 2099:
        return year - 621
    return None


def date_evidence(text, today, full_only=False):
    """The Jalali year a text is dated with. With full_only (page text), only a
    complete date counts: a year mentioned in passing says nothing about age."""
    text = text.translate(DIGITS)
    current_year = current_persian_year(today)
    numeric = NUMERIC_DATE.search(text)
    if numeric:
        raw_year, raw_month, raw_day = numeric.groups()
        year = explicit_year(raw_year)
        month, day = int(raw_month), int(raw_day)
        if year is not None and 1 <= month <= 12 and 1 <= day <= (31 if month <= 6 else 30):
            return year
    for pattern, reverse in ((MONTH_DAY, False), (DAY_MONTH, True)):
        found = pattern.finditer(text)
        # Group 3 is the year.
        match = next((m for m in found if m.group(3) or not full_only), None)
        if not match:
            continue
        if reverse:
            month, day, year = match.groups()
            month, day = MONTHS[month], int(day)
        else:
            day, month, year = match.groups()
            day, month = int(day), MONTHS[month]
        if not 1 <= day <= (31 if month <= 6 else 30):
            continue
        if year:
            py = explicit_year(year)
            if py is None: continue
        else:
            today_epoch = (today - date(1970, 1, 1)).days
            candidates = [y for y in (current_year, current_year - 1)
                if jalali_epoch_day(y, month, day) <= today_epoch + 1]
            if not candidates: continue
            py = max(candidates)
        return py
    if full_only:
        return None
    match = YEAR_CONTEXT.search(text)
    if match:
        return explicit_year(match.group(1))
    match = GREGORIAN_YEAR.search(text)
    return explicit_year(match.group(1)) if match else None


def title_year(title, today):
    """The latest recent Jalali year written alone in a title."""
    newest = current_persian_year(today) + 1
    years = [int(y) for y in BARE_YEAR.findall(title.translate(DIGITS))]
    return max((y for y in years if 1390 <= y <= newest), default=None)


def current_persian_year(today=None):
    today = today or date.today()
    # Approximate Nowruz boundary; sufficient for year-level freshness auditing.
    return today.year - (621 if (today.month, today.day) >= (3, 21) else 622)


def is_time_sensitive(query):
    return any(term in query for term in TIMELY)


def freshness_evidence(hit, today=None):
    today = today or date.today()
    title = hit.get("title", "")
    evidence = date_evidence(title, today)
    if evidence is None:
        evidence = title_year(title, today)
    source = "title"
    if evidence is None:
        evidence = date_evidence(hit.get("excerpt", ""), today, full_only=True)
        source = "excerpt"
    if evidence is None:
        return {"status": "undated", "year": None, "source": None}
    status = "current" if evidence >= current_persian_year(today) else "old"
    return {"status": status, "year": evidence, "source": source}


def first_freshness_state(row):
    if not row["hits"]:
        return "no_result"
    evidence = row.get("freshness", [])
    return evidence[0].get("status", "undated") if evidence else "undated"


def freshness_audit(rows):
    timely = [r for r in rows if r.get("time_sensitive", is_time_sensitive(r["query"]))]
    if not timely:
        return ["time-sensitive queries 0; no freshness audit applicable"]

    states = [first_freshness_state(row) for row in timely]
    current = states.count("current")
    old = states.count("old")
    undated = states.count("undated")
    no_result = states.count("no_result")
    top5_current = sum(
        any(item.get("status") == "current" for item in r.get("freshness", [])[:5])
        for r in timely
    )
    lines = [
        f"time-sensitive queries {len(timely)}; first result: current-year evidence "
        f"{current}, older-year evidence {old}, undated {undated}, no result {no_result}",
        f"top five contain at least one current-year date: {top5_current}/{len(timely)}",
    ]
    for row, state in zip(timely, states):
        if state in ("old", "undated", "no_result"):
            evidence_list = row.get("freshness", [])
            evidence = evidence_list[0] if evidence_list else {}
            year = evidence.get("year")
            source = evidence.get("source") or "-"
            title = row["hits"][0]["title"][:100] if row["hits"] else "no results"
            lines.append(
                f"{state}: {row['query']} | year={year if year is not None else '-'} "
                f"source={source} | {title}"
            )
    return lines



import os
import math
import time

VARIANTS = (
    "bm25_only", "bm25_pagerank", "hybrid_no_pagerank",
    "hybrid_full_no_pagerank", "hybrid_full_no_spam",
    "hybrid_full_no_quality", "hybrid_full_no_trust",
    "hybrid_full_no_authority", "hybrid_full", "hybrid_full_site_cap2",
)
TOP_K = 10
METRIC_K = 10


def passages(hit):
    title = hit.get("title", "")
    return ("\n".join((title, hit.get("description", ""), hit.get("excerpt", ""))),)


def key(query, text):
    return hashlib.sha1("\0".join((MODEL, query, text)).encode("utf-8")).hexdigest()


def cpu_workers():
    """One single-threaded model process per core."""
    return max(1, min(4, os.cpu_count() or 1))


def score_all(results):
    cache = {}
    for previous in (Path("previous/scores.json"), Path("previous/judged/scores.json")):
        if previous.exists():
            try:
                cache.update(json.loads(previous.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
    checkpoint = Path(os.environ.get("JUDGE_SCORE_CACHE", str(OUT / "scores.json")))
    for cache_path in {checkpoint, OUT / "scores.json"}:
        if cache_path.exists():
            try:
                cache.update(json.loads(cache_path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
    wanted = {}
    for row in results:
        for variant in VARIANTS:
            for hit in row["variants"][variant]["hits"]:
                for passage in passages(hit):
                    cache_key = key(row["query"], passage)
                    wanted[cache_key] = (row["query"], passage)
    todo = [item for item in wanted if item not in cache]
    workers = cpu_workers()
    print(f"Judge pairs={len(wanted)} cached={len(wanted)-len(todo)} pending={len(todo)} workers={workers}",
          flush=True)

    def save():
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        temp = checkpoint.with_suffix(".json.tmp")
        temp.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        temp.replace(checkpoint)

    if todo:
        import torch
        from sentence_transformers import CrossEncoder
        torch.set_num_threads(1)
        model = CrossEncoder(MODEL, max_length=256, device="cpu")
        pool = model.start_multi_process_pool(target_devices=["cpu"] * workers)
        try:
            wave = workers * 64
            deadline = float(os.environ.get("JUDGE_DEADLINE") or "inf")
            for start in range(0, len(todo), wave):
                if time.time() >= deadline:
                    # Stop inside the job limit so the score cache is saved.
                    message = (f"Time budget reached with {start}/{len(todo)} pairs scored; "
                               "run Judge again to continue from the saved scores.")
                    print(f"::error title=Judge scoring::{message}", flush=True)
                    raise SystemExit(message)
                batch = todo[start:start + wave]
                predicted = model.predict(
                    [wanted[item] for item in batch], batch_size=64, pool=pool,
                    chunk_size=64, show_progress_bar=False,
                )
                cache.update({item: round(float(score), 5) for item, score in zip(batch, predicted)})
                save()
                print(f"model checkpoint {min(start+len(batch),len(todo))}/{len(todo)}", flush=True)
        finally:
            model.stop_multi_process_pool(pool)
    else:
        save()
    return {item: cache[item] for item in wanted}


def hit_relevance(query, hit, scores):
    if is_spam_url(hit.get("url", "")):
        return 0.0
    return max(scores[key(query, passage)] for passage in passages(hit))


def grade(score):
    if score < 0.25:
        return 0
    if score < RELEVANT:
        return 1
    if score < 0.75:
        return 2
    return 3


def dcg(values):
    return sum((2 ** value - 1) / math.log2(index + 2) for index, value in enumerate(values))


def query_variant_metrics(row, variant, scores, union_scores):
    hits = row["variants"][variant]["hits"]
    ranked, seen = [], set()
    for hit in hits:
        if hit["url"] in seen:
            continue
        seen.add(hit["url"])
        relevance = hit_relevance(row["query"], hit, scores)
        ranked.append((hit, relevance, grade(relevance)))
    top10 = ranked[:METRIC_K]
    first = next((i for i, (_, score, _) in enumerate(top10, 1) if score >= RELEVANT), None)
    relevant10 = sum(score >= RELEVANT for _, score, _ in top10)
    relevant_pool_hits = sum(score >= RELEVANT for _, score, _ in ranked[:TOP_K])
    # The ideal ranking must use the same complete candidate universe and
    # grading function as the actual ranking, including grade-1 candidates.
    # Filtering the ideal list at RELEVANT while retaining grade-1 gains in
    # actual DCG can produce invalid nDCG values greater than 1.
    ideal = sorted((grade(score) for score in union_scores.values()), reverse=True)[:METRIC_K]
    relevant_pool_count = sum(score >= RELEVANT for score in union_scores.values())
    actual = [grade_value for _, _, grade_value in top10]
    ideal_dcg = dcg(ideal)
    return {
        "hits": ranked, "first_relevant_rank": first,
        "precision_at_10": relevant10 / METRIC_K,
        "mrr_at_10": 1 / first if first else 0.0,
        "ndcg_at_10": dcg(actual) / ideal_dcg if ideal_dcg else 0.0,
        "recall_at_10_candidate_pool": relevant_pool_hits / max(relevant_pool_count, 1),
        "relevant_in_top_10": relevant10, "relevant_in_top_k": relevant_pool_hits,
        "retrieval_ms": row["variants"][variant]["retrieval_ms"],
    }


def evaluate(results, scores):
    by_variant = {variant: [] for variant in VARIANTS}
    enriched = []
    for row in results:
        union = {}
        for variant in VARIANTS:
            for hit in row["variants"][variant]["hits"]:
                union[hit["url"]] = max(
                    union.get(hit["url"], 0.0), hit_relevance(row["query"], hit, scores)
                )
        relevant_pool_count = sum(score >= RELEVANT for score in union.values())
        variant_results = {}
        for variant in VARIANTS:
            measured = query_variant_metrics(row, variant, scores, union)
            by_variant[variant].append(measured)
            variant_results[variant] = measured
        enriched.append({
            "category": row["category"], "query": row["query"],
            "union_candidate_count": len(union),
            "union_relevant_candidate_count": relevant_pool_count,
            "variants": variant_results,
        })
    return by_variant, enriched


def quality_ablation_diagnostics(details):
    """Explain query-level changes when the quality multiplier is removed."""
    improved, worsened, unchanged = [], [], []
    by_category = defaultdict(lambda: {"improved": 0, "worsened": 0, "unchanged": 0})

    def hit_map(items):
        return {item["url"]: item for item in items}

    for row in details:
        full = row["variants"]["hybrid_full"]
        no_quality = row["variants"]["hybrid_full_no_quality"]
        full_metrics, no_quality_metrics = full["metrics"], no_quality["metrics"]
        delta = no_quality_metrics["precision_at_10"] - full_metrics["precision_at_10"]
        state = "improved" if delta > 0 else "worsened" if delta < 0 else "unchanged"
        by_category[row["category"]][state] += 1
        if state == "unchanged":
            unchanged.append(row["query"])
            continue

        full_hits, no_quality_hits = hit_map(full["top10"]), hit_map(no_quality["top10"])
        added = [item for url, item in no_quality_hits.items() if url not in full_hits]
        removed = [item for url, item in full_hits.items() if url not in no_quality_hits]

        def compact(item):
            signals = item.get("signals", {})
            page_quality = signals.get("quality", 0.5)
            site_quality = signals.get("site_quality", 0.5)
            return {
                "url": item["url"], "host": item.get("host"), "title": item.get("title"),
                "automatic_relevance": item["automatic_relevance"],
                "page_quality": page_quality, "site_quality": site_quality,
                "quality_factor": round(
                    1.0 + 0.2 * (page_quality - 0.5) + 0.2 * (site_quality - 0.5), 5
                ),
            }

        entry = {
            "category": row["category"], "query": row["query"],
            "precision_full": full_metrics["precision_at_10"],
            "precision_without_quality": no_quality_metrics["precision_at_10"],
            "delta_precision": round(delta, 5),
            "delta_mrr": round(
                no_quality_metrics["mrr_at_10"] - full_metrics["mrr_at_10"], 5
            ),
            "delta_ndcg": round(
                no_quality_metrics["ndcg_at_10"] - full_metrics["ndcg_at_10"], 5
            ),
            "only_without_quality": [compact(item) for item in added],
            "only_with_quality": [compact(item) for item in removed],
        }
        (improved if state == "improved" else worsened).append(entry)

    improved.sort(key=lambda item: item["delta_precision"], reverse=True)
    worsened.sort(key=lambda item: item["delta_precision"])
    return {
        "improved_count": len(improved), "worsened_count": len(worsened),
        "unchanged_count": len(unchanged),
        "by_category": {key: value for key, value in sorted(by_category.items())},
        "improved_queries": improved, "worsened_queries": worsened,
        "unchanged_queries": unchanged,
    }


def freshness_diagnostics(details):
    """Break first-result freshness down by category and retain actionable cases."""
    states = ("current", "old", "undated", "no_result")
    by_category = defaultdict(lambda: {state: 0 for state in states})
    issues = []
    for row in details:
        if not is_time_sensitive(row["query"]):
            continue
        top10 = row["variants"]["hybrid_full"]["top10"]
        first = top10[0] if top10 else None
        status = first["freshness"]["status"] if first else "no_result"
        by_category[row["category"]][status] += 1
        if status != "current":
            issues.append({
                "category": row["category"], "query": row["query"],
                "status": status, "first_result": first,
            })
    return {
        "by_category": {key: value for key, value in sorted(by_category.items())},
        "non_current_first_results": issues,
    }


def aggregate(rows):
    n = len(rows)
    avg = lambda name: round(sum(row[name] for row in rows) / max(n, 1), 5)
    return {
        "queries": n, "ndcg_at_10": avg("ndcg_at_10"),
        "mrr_at_10": avg("mrr_at_10"), "precision_at_10": avg("precision_at_10"),
        "recall_at_10_candidate_pool": avg("recall_at_10_candidate_pool"),
        "no_result_queries": sum(not row["hits"] for row in rows),
        "no_relevant_top10": sum(row["relevant_in_top_10"] == 0 for row in rows),
        "relevant_top10_total": sum(row["relevant_in_top_10"] for row in rows),
        "relevant_top_k_total": sum(row["relevant_in_top_k"] for row in rows),
        "mean_retrieval_ms": avg("retrieval_ms"),
    }


def main():
    OUT.mkdir(exist_ok=True)
    results = json.loads(Path("report/results.json").read_text(encoding="utf-8"))
    snapshot = json.loads(Path("report/snapshot.json").read_text(encoding="utf-8"))
    excerpts_path = Path("report/excerpts.json")
    excerpts = json.loads(excerpts_path.read_text(encoding="utf-8")) if excerpts_path.exists() else {}
    for row in results:
        for variant in VARIANTS:
            for hit in row["variants"][variant]["hits"]:
                hit["excerpt"] = excerpts.get(hit["url"], "")
    if snapshot.get("variants") != list(VARIANTS):
        raise RuntimeError("retrieval variants do not match evaluator variants")
    if len(results) != snapshot.get("query_count"):
        raise RuntimeError("retrieval result count does not match snapshot metadata")
    scoring_started = time.monotonic()
    scores = score_all(results)
    scoring_seconds = time.monotonic() - scoring_started
    snapshot.setdefault("stage_timings_seconds", {})["crossencoder_scoring"] = round(scoring_seconds, 2)
    by_variant, enriched = evaluate(results, scores)
    overall = {variant: aggregate(by_variant[variant]) for variant in VARIANTS}
    categories = {}
    for variant in VARIANTS:
        categories[variant] = {}
        for category in sorted({row["category"] for row in enriched}):
            selected = [row["variants"][variant] for row in enriched if row["category"] == category]
            categories[variant][category] = aggregate(selected)

    comparisons = (
        ("BM25 -> BM25 + PageRank", "bm25_only", "bm25_pagerank"),
        ("Hybrid: add PageRank", "hybrid_no_pagerank", "hybrid_full_no_pagerank"),
        ("Full: remove PageRank", "hybrid_full_no_pagerank", "hybrid_full"),
        ("Full: remove spam factor", "hybrid_full_no_spam", "hybrid_full"),
        ("Full: remove quality", "hybrid_full_no_quality", "hybrid_full"),
        ("Full: remove trust/distrust", "hybrid_full_no_trust", "hybrid_full"),
        ("Full: remove authority multiplier", "hybrid_full_no_authority", "hybrid_full"),
        ("Full: apply site cap of 2", "hybrid_full", "hybrid_full_site_cap2"),
        ("BM25 -> semantic hybrid", "bm25_only", "hybrid_no_pagerank"),
    )
    ablations = []
    for label, before, after in comparisons:
        ablations.append({
            "comparison": label, "from": before, "to": after,
            "delta_ndcg_at_10": round(overall[after]["ndcg_at_10"] - overall[before]["ndcg_at_10"], 5),
            "delta_mrr_at_10": round(overall[after]["mrr_at_10"] - overall[before]["mrr_at_10"], 5),
            "delta_recall_at_10_candidate_pool": round(
                overall[after]["recall_at_10_candidate_pool"] -
                overall[before]["recall_at_10_candidate_pool"], 5),
        })

    details = []
    for row in enriched:
        variants_detail = {}
        for variant in VARIANTS:
            measured = row["variants"][variant]
            variants_detail[variant] = {
                "metrics": {k: v for k, v in measured.items() if k != "hits"},
                "top10": [{
                    "url": hit["url"], "host": hit.get("host"), "title": hit.get("title"),
                    "automatic_relevance": round(score, 5), "grade": grade_value,
                    "vespa_score": hit.get("vespa_score"), "signals": hit.get("signals", {}),
                    "freshness": freshness_evidence(hit),
                } for hit, score, grade_value in measured["hits"][:METRIC_K]],
            }
        details.append({
            "category": row["category"], "query": row["query"],
            "union_candidate_count": row["union_candidate_count"],
            "union_relevant_candidate_count": row["union_relevant_candidate_count"],
            "variants": variants_detail,
        })

    weak = [row for row in enriched if row["variants"]["hybrid_full"]["relevant_in_top_10"] == 0]
    timely = [row for row in enriched if is_time_sensitive(row["query"])]
    freshness_counts = {state: 0 for state in ("current", "old", "undated", "no_result")}
    freshness_current_top10 = 0
    for row in timely:
        hits = row["variants"]["hybrid_full"]["hits"][:METRIC_K]
        states = [freshness_evidence(hit) for hit, _, _ in hits]
        first = states[0]["status"] if states else "no_result"
        freshness_counts[first] += 1
        freshness_current_top10 += any(item["status"] == "current" for item in states)

    lines = [
        f"# Paida2 Judge — snapshot {snapshot.get('snapshot_id')}", "",
        f"- Evaluation scope: **{snapshot.get('evaluation_scope', 'complete_index')}**",
        f"- Queries: **{len(results)}** (left out after retrieval errors: {len(snapshot.get('skipped_queries', []))})",
        f"- Variants: **{len(VARIANTS)}**; top **{TOP_K}** candidates per variant",
        f"- Automatic judge: {MODEL}; human labels: **none**",
        "- Recall@10 denominator is the unique relevant candidate pool found across all tested variants, not corpus-wide recall.",
        "- nDCG/MRR/Recall are automatic-model estimates, not human-ground-truth metrics.", "",
        "## Overall metrics", "",
        "| Variant | nDCG@10 | MRR@10 | P@10 | Candidate-pool Recall@10 | No relevant Top 10 | Mean retrieval ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for variant in VARIANTS:
        m = overall[variant]
        lines.append(
            f"| {variant} | {m['ndcg_at_10']:.4f} | {m['mrr_at_10']:.4f} | "
            f"{m['precision_at_10']:.4f} | {m['recall_at_10_candidate_pool']:.4f} | "
            f"{m['no_relevant_top10']} | {m['mean_retrieval_ms']:.1f} |"
        )
    lines += ["", "## Ablation deltas (to minus from)", "",
              "| Comparison | Δ nDCG@10 | Δ MRR@10 | Δ Recall@10 |",
              "|---|---:|---:|---:|"]
    for item in ablations:
        lines.append(
            f"| {item['comparison']} | {item['delta_ndcg_at_10']:+.4f} | "
            f"{item['delta_mrr_at_10']:+.4f} | {item['delta_recall_at_10_candidate_pool']:+.4f} |"
        )
    lines += ["", "## Per-category metrics", ""]
    for variant in VARIANTS:
        lines += [f"### {variant}", "",
                  "| Category | Queries | nDCG@10 | MRR@10 | P@10 | Recall@10 |",
                  "|---|---:|---:|---:|---:|---:|"]
        for category, m in categories[variant].items():
            lines.append(
                f"| {category} | {m['queries']} | {m['ndcg_at_10']:.4f} | "
                f"{m['mrr_at_10']:.4f} | {m['precision_at_10']:.4f} | "
                f"{m['recall_at_10_candidate_pool']:.4f} |"
            )
        lines.append("")
    lines += [
        "## Per-query results — every query",
        "",
        "| Query | Category | Full nDCG@10 | Full MRR@10 | Full P@10 | Full Recall@10 | Site-cap nDCG@10 | Site-cap MRR@10 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in enriched:
        full = row["variants"]["hybrid_full"]
        diverse = row["variants"]["hybrid_full_site_cap2"]
        lines.append(
            f"| {row['query']} | {row['category']} | {full['ndcg_at_10']:.3f} | "
            f"{full['mrr_at_10']:.3f} | {full['precision_at_10']:.3f} | "
            f"{full['recall_at_10_candidate_pool']:.3f} | "
            f"{diverse['ndcg_at_10']:.3f} | {diverse['mrr_at_10']:.3f} |"
        )
    lines += ["", "## Weak queries in hybrid_full", ""]
    for row in weak:
        lines.append(
            f"- {row['query']} ({row['category']}): no model-relevant result in Top 10; "
            f"union relevant candidates={row['union_relevant_candidate_count']}."
        )
    if not weak:
        lines.append("No query lacked a model-relevant result in the full profile Top 10.")
    quality_report = quality_ablation_diagnostics(details)
    freshness_report = freshness_diagnostics(details)

    lines += [
        "", "## Quality ablation diagnostics", "",
        f"- Removing Quality improves P@10 for {quality_report['improved_count']} queries, "
        f"worsens it for {quality_report['worsened_count']}, and leaves "
        f"{quality_report['unchanged_count']} unchanged.",
        "- Query-level changes and the page/site quality values of displaced results are in metrics.json.",
        "",
        "| Category | Improved without Quality | Worsened | Unchanged |",
        "|---|---:|---:|---:|",
    ]
    for category, counts in quality_report["by_category"].items():
        lines.append(
            f"| {category} | {counts['improved']} | {counts['worsened']} | {counts['unchanged']} |"
        )
    lines += ["", "Largest P@10 gains after removing Quality:", ""]
    for item in quality_report["improved_queries"][:20]:
        lines.append(
            f"- {item['query']} ({item['category']}): "
            f"{item['precision_full']:.2f} → {item['precision_without_quality']:.2f} "
            f"(Δ {item['delta_precision']:+.2f})"
        )
    lines += ["", "## Freshness audit — hybrid_full", "",
              f"- Time-sensitive queries: {len(timely)}",
              "- First result: " + ", ".join(f"{k}={v}" for k, v in freshness_counts.items()),
              f"- Top 10 contains current-year evidence: {freshness_current_top10}/{len(timely)}",
              "", "## Execution", "",
              f"- Parallel retrieval: {snapshot.get('parallelism', {})}",
              f"- Candidate hits: {snapshot.get('candidate_hit_count', 0)}; unique URLs: {snapshot.get('unique_candidate_urls', 0)}; excerpts: {snapshot.get('excerpt_count', 0)}",
              f"- Queries resumed from the snapshot cache: {snapshot.get('resumed_query_count', 0)}",
              f"- Excerpts reused from persistent cache: {snapshot.get('excerpt_cache_reused_count', 0)}",
              f"- Stage timings this run (seconds): {snapshot.get('stage_timings_seconds', {})}",
              f"- Unique query/passage pairs scored: {len(scores)}",
              f"- CrossEncoder CPU workers: {cpu_workers()}",
              "- Query embedding is batched; query retrieval and model inference are parallel.",
              "- Retrieval and scoring checkpoints are resumable and scoped to the selected snapshot.",
              "", "## Method and limitations", "",
              "- Automatic score grading: <0.25=0, 0.25–0.50=1, 0.50–0.75=2, ≥0.75=3; relevant threshold=0.50.",
              "- Candidate-pool Recall@10 is not full-corpus recall because only the union of tested top-10 lists is known.",
              "- Freshness is audited separately; current Vespa Judge profiles do not apply query-dependent freshness reranking.",
              "- The site-cap variant applies a two-results-per-host post-filter to the full-profile top-10 candidate list; it does not fetch beyond that list.",
              "- Trust ablation removes explicit trusted/distrust ranking boosts; PageRank graph source eligibility still uses the graph builder trust/spam policy.",
              "- All rank-profile comparisons require an index built with the current Judge schema profiles.", ""]
    summary = "\n".join(lines)
    OUT.mkdir(exist_ok=True)
    (OUT / "summary.md").write_text(summary, encoding="utf-8")
    detail_lines = [summary, "## Full query-by-query results", ""]
    for query_row in details:
        detail_lines += [
            f"### {query_row['query']} ({query_row['category']})",
            f"Candidate pool: {query_row['union_candidate_count']}; estimated relevant: {query_row['union_relevant_candidate_count']}",
            "",
        ]
        for variant in VARIANTS:
            variant_data = query_row["variants"][variant]
            metric = variant_data["metrics"]
            detail_lines.append(
                f"#### {variant}: nDCG@10={metric['ndcg_at_10']:.4f}, "
                f"MRR@10={metric['mrr_at_10']:.4f}, P@10={metric['precision_at_10']:.4f}, "
                f"Recall@10={metric['recall_at_10_candidate_pool']:.4f}"
            )
            for position, hit in enumerate(variant_data["top10"], 1):
                signal_text = ", ".join(
                    f"{name}={value}" for name, value in hit["signals"].items()
                )
                detail_lines.append(
                    f"{position}. [{hit['automatic_relevance']:.3f}/grade {hit['grade']}] "
                    f"{hit.get('title') or '(no title)'} — {hit['url']} "
                    f"| signals: {signal_text or 'not returned'} "
                    f"| freshness: {hit['freshness']['status']}"
                )
            detail_lines.append("")
    (OUT / "judged.md").write_text("\n".join(detail_lines), encoding="utf-8")
    (OUT / "scores.json").write_text(json.dumps(scores, ensure_ascii=False), encoding="utf-8")
    (OUT / "metrics.json").write_text(json.dumps({
        "snapshot": snapshot, "overall": overall, "categories": categories,
        "ablations": ablations, "weak_query_count": len(weak),
        "weak_queries": [row["query"] for row in weak],
        "unique_scored_pairs": len(scores), "query_details": details,
        "freshness": {"time_sensitive_queries": len(timely),
                      "first_result_states": freshness_counts,
                      "top10_with_current_year": freshness_current_top10,
                      **freshness_report},
        "quality_ablation": quality_report,
        "methodology": {"automatic_judge": MODEL, "human_labels": False,
                        "relevance_threshold": RELEVANT, "top_k": TOP_K,
                        "candidate_pool_recall": True},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "judged.json").write_text(json.dumps(details, ensure_ascii=False), encoding="utf-8")
    (OUT / "snapshot.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print(summary)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(summary + "\n")
    notice = (f"Judge complete: snapshot={snapshot.get('snapshot_id')}; queries={len(results)}; "
              f"hybrid_full nDCG@10={overall['hybrid_full']['ndcg_at_10']:.4f}; "
              f"MRR@10={overall['hybrid_full']['mrr_at_10']:.4f}; weak={len(weak)}")
    print("::notice::" + notice.replace("%", "%25").replace("\n", "%0A"))


if __name__ == "__main__":
    main()
