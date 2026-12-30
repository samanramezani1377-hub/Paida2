import unittest

from prepare_fineweb2_ir import convert_triplet_rows


class FineWeb2ImportTests(unittest.TestCase):
    def test_converts_triplets_as_synthetic_training_only(self):
        rows = convert_triplet_rows([
            {"shared_id": 7, "query": "پایتخت ایران", "pos": "تهران پایتخت ایران است", "neg": "اصفهان شهری تاریخی است"},
            {"shared_id": 7, "query": "پایتخت ایران", "pos": "تهران پایتخت ایران است", "neg": "شیراز شهری تاریخی است"},
            {"shared_id": 8, "query": "آب و هوا", "pos": "پیش‌بینی هوا", "neg": "دستور پخت غذا"},
        ], max_queries=2, max_negatives=1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["split"], "train")
        self.assertEqual({c["label_source"] for c in rows[0]["candidates"]}, {"synthetic"})
        self.assertEqual(sum(c["label"] == 1 for c in rows[0]["candidates"]), 1)
        self.assertEqual(sum(c["label"] == 0 for c in rows[0]["candidates"]), 1)

    def test_stops_at_query_limit_without_scanning_next_query(self):
        rows = convert_triplet_rows([
            {"shared_id": 1, "query": "q1", "pos": "p1", "neg": "n1"},
            {"shared_id": 2, "query": "q2", "pos": "p2", "neg": "n2"},
        ], max_queries=1)
        self.assertEqual([row["query_id"] for row in rows], ["fineweb2-ir-fa-1"])

    def test_rejects_missing_triplet_fields(self):
        with self.assertRaises(ValueError):
            convert_triplet_rows([{"shared_id": 1, "query": "q", "pos": "p"}])


if __name__ == "__main__":
    unittest.main()
