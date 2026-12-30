import random
import unittest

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


if __name__ == "__main__":
    unittest.main()
