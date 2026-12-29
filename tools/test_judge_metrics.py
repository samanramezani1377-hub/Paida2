import unittest

from tools import judge


class JudgeMetricTests(unittest.TestCase):
    def make_hit(self, url, title):
        return {"url": url, "title": title, "description": "", "excerpt": ""}

    def test_ndcg_ideal_includes_grade_one_candidates(self):
        query = "sample query"
        grade_one = self.make_hit("https://example.com/low", "low relevance")
        grade_two = self.make_hit("https://example.com/high", "high relevance")
        scores = {
            judge.key(query, judge.passages(grade_one)[0]): 0.30,
            judge.key(query, judge.passages(grade_two)[0]): 0.60,
        }
        row = {
            "query": query,
            "variants": {
                "test": {
                    # The lower-grade result appears before the higher-grade one.
                    "hits": [grade_one, grade_two],
                    "retrieval_ms": 1.0,
                }
            },
        }
        union_scores = {
            grade_one["url"]: 0.30,
            grade_two["url"]: 0.60,
        }

        measured = judge.query_variant_metrics(row, "test", scores, union_scores)

        # The ideal ordering contains both grade 2 and grade 1. Filtering
        # grade 1 out of the denominator would make this actual order exceed 1.
        self.assertGreater(measured["ndcg_at_10"], 0.0)
        self.assertLessEqual(measured["ndcg_at_10"], 1.0)
        self.assertAlmostEqual(measured["recall_at_10_candidate_pool"], 1.0)

    def test_ndcg_is_zero_when_candidate_pool_has_no_gain(self):
        query = "empty relevance"
        hit = self.make_hit("https://example.com/none", "not relevant")
        scores = {judge.key(query, judge.passages(hit)[0]): 0.10}
        row = {
            "query": query,
            "variants": {"test": {"hits": [hit], "retrieval_ms": 1.0}},
        }

        measured = judge.query_variant_metrics(
            row, "test", scores, {hit["url"]: 0.10}
        )

        self.assertEqual(measured["ndcg_at_10"], 0.0)
        self.assertEqual(measured["recall_at_10_candidate_pool"], 0.0)


if __name__ == "__main__":
    unittest.main()
