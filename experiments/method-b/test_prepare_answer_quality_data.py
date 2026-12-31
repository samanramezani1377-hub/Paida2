import random
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import prepare_answer_quality_data as builder


class DistractorSamplingTests(unittest.TestCase):
    def test_default_distractor_sample_size_is_64(self):
        self.assertEqual(builder.DISTRACTOR_SAMPLE_SIZE, 64)
    def test_sampling_is_bounded_and_excludes_own_document_and_answer_leaks(self):
        pool = [
            {"text": f"متن عمومی شماره {index} درباره موضوع متفاوت", "doc_id": f"doc-{index}"}
            for index in range(1000)
        ]
        pool.append({"text": "پاسخ محرمانه در این متن است", "doc_id": "doc-answer"})
        item = {
            "question": "پرسش درباره موضوع عمومی",
            "answer": "پاسخ محرمانه",
            "answerable": True,
            "doc_id": "doc-10"
        }
        scored, inspected = builder.sample_distractors(pool, item, random.Random(42), sample_size=32)
        self.assertEqual(inspected, 32)
        self.assertLessEqual(len(scored), 32)
        self.assertTrue(all(doc_id != item["doc_id"] for _, _, doc_id in scored))
        self.assertTrue(all(not builder.contains_answer(text, item["answer"]) for _, text, _ in scored))

    def test_negative_selection_includes_hard_and_random_retrieval_negatives(self):
        same = [f"سند منبع نزدیک شماره {i}" for i in range(10)]
        scored = [(i, f"متن بازیابی شماره {i}", f"doc-{i}") for i in range(20)]
        selected = builder.select_negative_candidates(same, "source-doc", scored, 8, random.Random(7))
        self.assertEqual(len(selected), 8)
        self.assertLessEqual(
            sum(row["kind"] == "same_document_near_miss" for row in selected),
            builder.MAX_SAME_DOCUMENT_NEGATIVES
        )
        hard = [row for row in selected if row["kind"] == "hard_retrieval_distractor"]
        random_rows = [row for row in selected if row["kind"] == "retrieval_distractor"]
        self.assertEqual(len(hard), builder.MAX_HARD_RETRIEVAL_NEGATIVES)
        self.assertTrue(random_rows)
        self.assertTrue(all(row["doc_id"] == "source-doc" for row in selected if row["kind"] == "same_document_near_miss"))
        self.assertIn("متن بازیابی شماره 19", [row["text"] for row in hard])

    def test_sampling_is_reproducible_for_same_seed(self):
        pool = [
            {"text": f"متن نمونه شماره {index} برای آزمون", "doc_id": f"doc-{index}"}
            for index in range(80)
        ]
        item = {"question": "سؤال نمونه", "answer": "جواب", "answerable": True, "doc_id": "source"}
        first = builder.sample_distractors(pool, item, random.Random(123), sample_size=20)
        second = builder.sample_distractors(pool, item, random.Random(123), sample_size=20)
        self.assertEqual(first, second)

    def test_rejects_non_positive_sample_size(self):
        with self.assertRaises(ValueError):
            builder.sample_distractors([], {"question": "q", "doc_id": "d", "answerable": False, "answer": ""}, random.Random(1), 0)

    def test_build_keeps_every_bundle_between_five_and_thirteen_candidates(self):
        splits = {}
        for split in builder.SPLITS:
            rows = []
            for index in range(18):
                sentences = [f"جمله شماره {n} درباره موضوع علمی متفاوت برای سند {index}" for n in range(10)]
                answerable = index < 14
                if answerable:
                    sentences[4] += f" و پاسخ ویژه {index}"
                rows.append({
                    "question": f"این سؤال درباره سند شماره {index} چیست؟",
                    "context": ". ".join(sentences) + ".",
                    "model_answer": f"پاسخ ویژه {index}" if answerable else "",
                    "is_answerable": answerable
                })
            splits[split] = rows
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "bundles.jsonl"
            with patch.object(builder, "load_dataset", return_value=splits):
                builder.build(output, seed=20261229)
            grouped = {}
            for line in output.read_text(encoding="utf-8").splitlines():
                row = __import__("json").loads(line)
                grouped.setdefault((row["split"], row["case_id"]), []).append(row)
            self.assertTrue(grouped)
            for bundle in grouped.values():
                self.assertGreaterEqual(len(bundle), builder.MIN_CANDIDATES)
                self.assertLessEqual(len(bundle), builder.MAX_CANDIDATES)


if __name__ == "__main__":
    unittest.main()
