import unittest

from tools.prepare_direct_answer_candidates import build_candidates


def page(url, body):
    return {"url": url, "title": url, "description": "", "body": body}


class FixedCandidateDatasetTests(unittest.TestCase):
    def setUp(self):
        self.cases = [
            {
                "id": "a",
                "category": "geography",
                "query": "پایتخت ژاپن چیست؟",
                "answerable": True,
                "accepted_answers": ["توکیو"],
                "expected_facts": [],
                "pages": [page("https://fixture.test/japan", "پایتخت ژاپن توکیو است و مرکز سیاسی کشور است.")],
            },
            {
                "id": "b",
                "category": "geography",
                "query": "پایتخت فرانسه چیست؟",
                "answerable": True,
                "accepted_answers": ["پاریس"],
                "expected_facts": [],
                "pages": [page("https://fixture.test/france", "پایتخت فرانسه پاریس است و مرکز سیاسی کشور است.")],
            },
            {
                "id": "c",
                "category": "unanswerable",
                "query": "رمز خصوصی ناشناس چیست؟",
                "answerable": False,
                "accepted_answers": [],
                "expected_facts": [],
                "pages": [page("https://fixture.test/private", "رمز خصوصی اطلاعات محرمانه است و منتشر نشده است.")],
            },
        ]

    def test_builds_deterministic_pools_with_positive_and_distractor_pages(self):
        first = build_candidates(self.cases, max_pages=3)
        second = build_candidates(self.cases, max_pages=3)
        self.assertEqual(first, second)
        self.assertEqual([len(case["pages"]) for case in first], [3, 3, 3])
        self.assertIn("https://fixture.test/japan", {p["url"] for p in first[0]["pages"]})
        self.assertIn("https://fixture.test/france", {p["url"] for p in first[1]["pages"]})
        self.assertIn("https://fixture.test/private", {p["url"] for p in first[2]["pages"]})

    def test_does_not_duplicate_urls_inside_a_case(self):
        prepared = build_candidates(self.cases, max_pages=3)
        for case in prepared:
            urls = [page["url"] for page in case["pages"]]
            self.assertEqual(len(urls), len(set(urls)))

    def test_preserves_labels_and_case_metadata(self):
        prepared = build_candidates(self.cases, max_pages=3)
        self.assertEqual(prepared[0]["accepted_answers"], ["توکیو"])
        self.assertTrue(prepared[0]["answerable"])
        self.assertFalse(prepared[2]["answerable"])

    def test_rejects_missing_pages_and_invalid_pool_size(self):
        with self.assertRaises(ValueError):
            build_candidates([{"id": "empty", "pages": []}], max_pages=3)
        with self.assertRaises(ValueError):
            build_candidates(self.cases, max_pages=1)


if __name__ == "__main__":
    unittest.main()
