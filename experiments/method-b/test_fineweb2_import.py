import json
import tempfile
import unittest
from pathlib import Path

from prepare_fineweb2_ir import convert_triplet_rows
from train_eval import load


class FineWeb2ImportTests(unittest.TestCase):
    def test_groups_triplets_by_shared_query(self):
        rows = convert_triplet_rows([
            {"shared_id": 7, "query": "پایتخت ایران", "pos": "تهران پایتخت ایران است", "neg": "اصفهان شهری تاریخی است"},
            {"shared_id": 7, "query": "پایتخت ایران", "pos": "تهران پایتخت ایران است", "neg": "شیراز شهری تاریخی است"},
            {"shared_id": 8, "query": "آب و هوا", "pos": "پیش‌بینی هوا", "neg": "دستور پخت غذا"},
        ], max_triplets=3)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["query_id"].startswith("fineweb2-ir-fa-"))
        self.assertEqual(rows[0]["split"], "train")
        self.assertEqual({c["label_source"] for c in rows[0]["candidates"]}, {"synthetic"})
        self.assertEqual(sum(c["label"] == 1 for c in rows[0]["candidates"]), 1)
        self.assertEqual(sum(c["label"] == 0 for c in rows[0]["candidates"]), 2)


    def test_same_shared_id_with_different_queries_stays_separate(self):
        rows = convert_triplet_rows([
            {"shared_id": "shared-1", "query": "پایتخت ایران", "pos": "تهران", "neg": "اصفهان"},
            {"shared_id": "shared-1", "query": "جمعیت ایران", "pos": "جمعیت کشور", "neg": "آب و هوا"},
            {"shared_id": "shared-1", "query": "پایتخت ایران", "pos": "تهران پایتخت است", "neg": "شیراز"},
        ], max_triplets=3)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["query"] for row in rows}, {"پایتخت ایران", "جمعیت ایران"})
        by_query = {row["query"]: row for row in rows}
        self.assertEqual(len(by_query["پایتخت ایران"]["candidates"]), 4)
        self.assertEqual(len(by_query["جمعیت ایران"]["candidates"]), 2)
        self.assertNotEqual(
            by_query["پایتخت ایران"]["query_id"],
            by_query["جمعیت ایران"]["query_id"],
        )
        repeated = convert_triplet_rows([
            {"shared_id": "shared-1", "query": "پایتخت ایران", "pos": "تهران", "neg": "اصفهان"},
            {"shared_id": "shared-1", "query": "جمعیت ایران", "pos": "جمعیت کشور", "neg": "آب و هوا"},
        ], max_triplets=2)
        self.assertEqual(
            {row["query"]: row["query_id"] for row in rows},
            {row["query"]: row["query_id"] for row in repeated},
        )

    def test_caps_triplet_rows_before_grouping(self):
        rows = convert_triplet_rows([
            {"shared_id": 1, "query": "q1", "pos": "p1", "neg": "n1"},
            {"shared_id": 1, "query": "q1", "pos": "p2", "neg": "n2"},
            {"shared_id": 2, "query": "q2", "pos": "p3", "neg": "n3"},
        ], max_triplets=2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["candidates"]), 4)

    def test_rejects_conflicting_labels_for_same_document(self):
        with self.assertRaisesRegex(ValueError, "both positive and negative"):
            convert_triplet_rows([
                {"shared_id": 1, "query": "q", "pos": "same", "neg": "n"},
                {"shared_id": 1, "query": "q", "pos": "p", "neg": "same"},
            ])

    def test_synthetic_labels_are_train_only(self):
        base = {
            "query_id": "q1", "query": "query", "candidates": [
                {"doc_id": "p", "text": "positive", "label": 1, "label_source": "synthetic"},
                {"doc_id": "n", "text": "negative", "label": 0, "label_source": "synthetic"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dataset.jsonl"
            path.write_text(json.dumps({**base, "split": "train"}) + "\n", encoding="utf-8")
            self.assertEqual(len(load(path)), 1)
            path.write_text(json.dumps({**base, "split": "validation"}) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "synthetic labels are allowed only"):
                load(path)

    def test_rejects_missing_triplet_fields(self):
        with self.assertRaises(ValueError):
            convert_triplet_rows([{"shared_id": 1, "query": "q", "pos": "p"}])


if __name__ == "__main__":
    unittest.main()
