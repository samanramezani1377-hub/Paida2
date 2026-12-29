import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

import span_head as s


class SpanHeadTests(unittest.TestCase):
    def test_loader_keeps_unanswerable_and_repairs_offsets(self):
        data = {"data": [{"paragraphs": [{"context": "ارتفاع ۱۲ متر است", "qas": [
            {"question": "q1", "answers": [{"text": "۱۲ متر", "answer_start": 0}]},
            {"question": "q2", "answers": [], "is_impossible": True},
            {"question": "q3", "answers": []},
        ]}]}]}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            examples = s.load_examples(path)
        self.assertEqual([e["spans"] for e in examples], [[(7, 13)], []])

    def test_byte_offsets_become_character_offsets(self):
        tokens = [{"special": True, "start": None, "stop": None},
                  {"special": False, "start": 0, "stop": 4},
                  {"special": False, "start": 4, "stop": 7}]
        self.assertEqual(s.char_offsets("آب ok", tokens, "byte"), [None, (0, 2), (2, 5)])

    def test_truncated_answer_is_not_treated_as_unanswerable(self):
        example = {"question": "q", "context": "abc def", "spans": [(4, 7)]}
        base = len(s.TEMPLATE_PREFIX.format(question="q"))
        offsets = [None, (base, base + 3)]
        item = s.passage_item(example, offsets, np.zeros((2, s.DIM), np.float32))
        self.assertIsNone(item["gold"])

    def test_training_learns_a_separable_span(self):
        x = np.zeros((4, s.DIM), np.float32)
        x[2, 0] = 1.0
        item = {"x": x, "gold": (2, 2), "spans": [None, (0, 3), (4, 7), (8, 11)],
                "answers": ["def"], "context": "abc def ghi"}
        weights, bias = s.train([item] * 8, [item], epochs=40, seed=1, learning_rate=0.1)
        text, margin = s.predict(weights, bias, item)
        self.assertEqual(text, "def")
        self.assertGreater(margin, 0)

    def test_metrics_count_rejected_unanswerable_as_correct(self):
        rows = [{"margin": 2.0, "answerable": True, "f1": 1.0, "em": True},
                {"margin": -1.0, "answerable": False, "f1": 0.0, "em": False}]
        self.assertEqual(s.metrics(rows, 0.0)["overall_f1"], 1.0)


if __name__ == "__main__":
    unittest.main()
