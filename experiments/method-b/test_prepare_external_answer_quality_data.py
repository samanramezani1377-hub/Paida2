import unittest

from prepare_external_answer_quality_data import (
    convert_pquad_payload,
    convert_web_records,
    flatten_pquad,
)


class ExternalPersianDataTests(unittest.TestCase):
    def test_web_qrels_become_answerable_groups_with_human_labels(self):
        queries = [{"_id": "q1", "text": "سؤال فارسی"}]
        corpus = [{"_id": str(i), "title": "", "text": f"متن سند {i}"} for i in range(5)]
        qrels = [
            {"query-id": "q1", "corpus-id": "0", "score": 1},
            *[{"query-id": "q1", "corpus-id": str(i), "score": 0} for i in range(1, 5)],
            {"query-id": "q2", "corpus-id": "0", "score": 0},
        ]
        rows, stats = convert_web_records(queries, corpus, qrels, seed=7, max_queries=20)
        self.assertEqual(len(rows), 5)
        self.assertEqual({row["label"] for row in rows}, {0, 1})
        self.assertTrue(all(row["answerable"] for row in rows))
        self.assertTrue(all(row["split"] == "train" for row in rows))
        self.assertEqual(stats["answerable_groups"], 1)

    def test_web_conversion_is_deterministic(self):
        queries = [{"_id": "q1", "text": "سؤال"}]
        corpus = [{"_id": str(i), "text": f"سند {i}"} for i in range(6)]
        qrels = [
            {"query-id": "q1", "corpus-id": "0", "score": 1},
            *[{"query-id": "q1", "corpus-id": str(i), "score": 0} for i in range(1, 6)],
        ]
        first, _ = convert_web_records(queries, corpus, qrels, seed=11, max_queries=10)
        second, _ = convert_web_records(queries, corpus, qrels, seed=11, max_queries=10)
        self.assertEqual(first, second)

    def test_pquad_empty_answer_list_means_unanswerable(self):
        payload = {"data": [{"paragraphs": [{
            "context": "متن دارای پاسخ تهران است.",
            "qas": [
                {"id": "a", "question": "پایتخت ایران چیست؟",
                 "answers": [{"text": "تهران", "answer_start": 20}]},
                {"id": "b", "question": "پایتخت کشور فرضی چیست؟", "answers": []},
            ],
        }]}]}
        flattened = flatten_pquad(payload)
        self.assertEqual(len(flattened), 2)
        self.assertEqual([row["answerable"] for row in flattened], [True, False])
        rows, stats = convert_pquad_payload(payload, seed=5, max_questions=10)
        self.assertEqual([row["label"] for row in rows], [1, 0])
        self.assertEqual(stats["unanswerable_groups"], 1)
        self.assertTrue(all(row["split"] == "train" for row in rows))


if __name__ == "__main__":
    unittest.main()
