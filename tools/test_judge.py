"""Unit tests for Judge query isolation and Persian freshness audits."""
import unittest
from datetime import date
from pathlib import Path

from judge import (
    current_persian_year, first_freshness_state, freshness_audit,
    freshness_evidence, is_time_sensitive, grade, dcg, aggregate, VARIANTS,
)
from judge_search import load_queries, VARIANTS as SEARCH_VARIANTS
from judge_text import index_text, query_terms



class AutomaticMetricTests(unittest.TestCase):
    def test_grade_thresholds_are_stable(self):
        self.assertEqual([grade(x) for x in (0.0, 0.249, 0.25, 0.499, 0.5, 0.749, 0.75, 1.0)],
                         [0, 0, 1, 1, 2, 2, 3, 3])

    def test_dcg_rewards_relevant_results_earlier(self):
        self.assertGreater(dcg([3, 0, 0]), dcg([0, 0, 3]))

    def test_all_ablation_variants_are_present(self):
        self.assertEqual(len(VARIANTS), 10)
        self.assertEqual(VARIANTS, SEARCH_VARIANTS)
        self.assertIn("hybrid_full", VARIANTS)
        self.assertIn("hybrid_full_no_pagerank", VARIANTS)
        self.assertIn("hybrid_full_no_spam", VARIANTS)
        self.assertIn("hybrid_full_no_quality", VARIANTS)
        self.assertIn("hybrid_full_no_trust", VARIANTS)
        self.assertIn("hybrid_full_no_authority", VARIANTS)
        self.assertIn("hybrid_full_site_cap2", VARIANTS)

    def test_aggregate_reports_empty_query_count(self):
        result = aggregate([{
            "ndcg_at_10": 0.5, "mrr_at_10": 0.25, "precision_at_10": 0.2,
            "recall_at_50_candidate_pool": 0.4, "hits": [],
            "relevant_in_top_10": 0, "relevant_in_top_50": 0, "retrieval_ms": 10,
        }])
        self.assertEqual(result["no_result_queries"], 1)
        self.assertEqual(result["ndcg_at_10"], 0.5)


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 15)

    def test_persian_year_boundary(self):
        self.assertEqual(current_persian_year(self.today), 1405)
        self.assertEqual(current_persian_year(date(2026, 1, 1)), 1404)

    def test_current_persian_year_in_title(self):
        hit = {"title": "قیمت دلار امروز ۲۳ آذر ۱۴۰۵"}
        self.assertEqual(
            freshness_evidence(hit, self.today),
            {"status": "current", "year": 1405, "source": "title"},
        )

    def test_old_persian_year_in_title(self):
        hit = {"title": "نتایج کنکور سراسری سال ۱۴۰۴"}
        self.assertEqual(freshness_evidence(hit, self.today)["status"], "old")

    def test_gregorian_years(self):
        self.assertEqual(
            freshness_evidence({"title": "News published in 2026"}, self.today)["status"],
            "current",
        )
        self.assertEqual(
            freshness_evidence({"title": "News published in 2025"}, self.today)["status"],
            "old",
        )

    def test_excerpt_fallback(self):
        result = freshness_evidence(
            {"title": "قیمت روز", "excerpt": "آخرین به‌روزرسانی ۲۲ آذر ۱۴۰۵"},
            self.today,
        )
        self.assertEqual(result, {"status": "current", "year": 1405, "source": "excerpt"})

    def test_month_day_without_year_is_inferred(self):
        hit = {"title": "قیمت دلار امروز ۲۳ آذر"}
        self.assertEqual(
            freshness_evidence(hit, self.today),
            {"status": "current", "year": 1405, "source": "title"},
        )

    def test_unanchored_number_is_not_a_date(self):
        hit = {"title": "اخبار پرسپولیس: 1342"}
        self.assertEqual(
            freshness_evidence(hit, self.today),
            {"status": "undated", "year": None, "source": None},
        )

    def test_future_month_day_uses_previous_plausible_year(self):
        hit = {"title": "خبر ۱۲ دی"}
        self.assertEqual(freshness_evidence(hit, self.today)["status"], "old")

    def test_undated_result(self):
        self.assertEqual(freshness_evidence({"title": "صفحه اصلی"}, self.today)["status"],
                         "undated")

    def test_bare_year_in_title_beats_page_text(self):
        hit = {"title": "شرایط ثبت نام ۱۴۰۴", "excerpt": "تأسیس در سال ۱۳۹۱"}
        self.assertEqual(freshness_evidence(hit, self.today),
                         {"status": "old", "year": 1404, "source": "title"})

    def test_year_mentioned_in_page_text_is_not_a_date(self):
        hit = {"title": "انتخاب رشته", "excerpt": "دانشگاه آزاد در سال ۱۳۶۱ تأسیس شد"}
        self.assertEqual(freshness_evidence(hit, self.today)["status"], "undated")

    def test_query_intent_detection(self):
        self.assertTrue(is_time_sensitive("نتایج کنکور سراسری"))
        self.assertTrue(is_time_sensitive("قیمت گوشی امروز"))
        self.assertTrue(is_time_sensitive("منابع کنکور تجربی"))
        self.assertTrue(is_time_sensitive("نمونه سوال امتحان نهایی"))
        self.assertFalse(is_time_sensitive("کارتون کودکانه"))

    def test_no_result_is_counted_without_index_error(self):
        row = {"query": "قیمت روز خودرو", "hits": [], "time_sensitive": True,
               "freshness": []}
        self.assertEqual(first_freshness_state(row), "no_result")
        self.assertIn("no result 1", freshness_audit([row])[0])


class QuerySetTests(unittest.TestCase):
    def test_query_set_is_unique_and_has_no_domain_targets(self):
        rows = load_queries(Path("queries/judge.tsv"))
        self.assertEqual(len(rows), 471)
        self.assertEqual(len({row["query"] for row in rows}), 471)
        counts = {}
        for row in rows:
            counts[row["category"]] = counts.get(row["category"], 0) + 1
        self.assertEqual(counts["video"], 20)
        self.assertEqual(counts["education"], 25)
        source = Path("queries/judge.tsv").read_text(encoding="utf-8")
        self.assertNotIn("\t", "\n".join(line for line in source.splitlines()
                                          if line and not line.startswith("#")))

    def test_persian_normalization_matches_core_cases(self):
        self.assertEqual(query_terms("كتاب فارسی"), ["کتاب", "فارسی"])
        self.assertEqual(query_terms("کاربران"), ["کاربر"])
        self.assertEqual(query_terms("می روم"), ["میرو"])
        indexed = index_text("کاربران دست‌دوم")
        self.assertIn("کاربران", indexed.split())
        self.assertIn("کاربر", indexed.split())


if __name__ == "__main__":
    unittest.main()
