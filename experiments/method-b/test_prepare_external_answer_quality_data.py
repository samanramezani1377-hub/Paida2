import unittest

from prepare_external_answer_quality_data import convert_web_records


class PersianWebRetrievalDataTests(unittest.TestCase):
    def _fixture(self):
        queries = [{"_id": "train_0", "text": "سؤال فارسی"}]
        corpus = [
            {"_id": str(i), "title": f"عنوان {i}", "text": f"متن سند {i}"}
            for i in range(6)
        ]
        qrels = [
            {"query-id": "train_0", "corpus-id": "0", "score": 1},
            {"query-id": "train_0", "corpus-id": "1", "score": 1},
            *[
                {"query-id": "train_0", "corpus-id": str(i), "score": 0}
                for i in range(2, 6)
            ],
        ]
        return queries, corpus, qrels

    def test_real_dataset_field_names_convert_to_complete_groups(self):
        queries, corpus, qrels = self._fixture()
        rows, stats = convert_web_records(queries, corpus, qrels, seed=7, max_queries=20)
        self.assertEqual(len(rows), 6)
        self.assertEqual({row["label"] for row in rows}, {0, 1})
        self.assertTrue(all(row["answerable"] for row in rows))
        self.assertTrue(all(row["split"] == "train" for row in rows))
        self.assertTrue(all(row["review_status"] == "source-human-labelled" for row in rows))
        self.assertTrue(all(row["review_method"] == "published_dataset_qrels" for row in rows))
        self.assertEqual(stats["answerable_groups"], 1)
        self.assertEqual(len({row["case_id"] for row in rows}), 1)

    def test_conversion_is_deterministic(self):
        queries, corpus, qrels = self._fixture()
        first, _ = convert_web_records(queries, corpus, qrels, seed=11, max_queries=10)
        second, _ = convert_web_records(queries, corpus, qrels, seed=11, max_queries=10)
        self.assertEqual(first, second)

    def test_groups_without_positive_or_negative_are_excluded(self):
        queries = [{"_id": "q1", "text": "سؤال"}, {"_id": "q2", "text": "سؤال دوم"}]
        corpus = [{"_id": "1", "text": "سند"}]
        qrels = [
            {"query-id": "q1", "corpus-id": "1", "score": 1},
            {"query-id": "q2", "corpus-id": "1", "score": 0},
        ]
        rows, stats = convert_web_records(queries, corpus, qrels, seed=3, max_queries=10)
        self.assertEqual(rows, [])
        self.assertEqual(stats["eligible_query_groups"], 0)


if __name__ == "__main__":
    unittest.main()
