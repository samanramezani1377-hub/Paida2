import json
import tempfile
import unittest
from pathlib import Path
import numpy as np
import train_answer_quality as t

class AnswerQualityTests(unittest.TestCase):
    def row(self, case, label, answerable, split="train"):
        return {"case_id":case,"query":"سؤال نمونه","text":"متن نمونه برای آزمون","label":label,"answerable":answerable,"split":split}

    def test_loader_accepts_multi_document_candidates(self):
        rows=[self.row("q1",1,True),self.row("q1",0,True)]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"data.jsonl"
            path.write_text("".join(json.dumps(row,ensure_ascii=False)+"\n" for row in rows),encoding="utf-8")
            self.assertEqual(len(t.load_examples(path)),2)

    def test_group_metrics_measure_false_abstention_and_false_answer(self):
        rows=[self.row("answerable",1,True),self.row("answerable",0,True),
              self.row("hidden",0,False),self.row("unanswerable",0,False)]
        result=t.evaluate(rows,np.array([1,0,0,0]),np.array([0.1,0.9,0.2,0.95]),0.5)
        self.assertEqual(result["false_abstention_groups"],1)
        self.assertEqual(result["false_answer_groups"],1)
        self.assertEqual(result["answerable_groups"],1)
        self.assertEqual(result["unanswerable_groups"],2)

    def test_no_threshold_meets_target_returns_none_instead_of_silent_all_abstain_cutoff(self):
        y = np.array([1, 1, 0, 0])
        scores = np.array([0.40, 0.30, 0.90, 0.80])
        self.assertIsNone(t.choose_threshold(y, scores, 0.90))

    def test_diagnostic_threshold_reports_best_nonempty_point_without_deploying_it(self):
        y = np.array([1, 1, 0, 0])
        scores = np.array([0.40, 0.30, 0.90, 0.80])
        cutoff = t.choose_diagnostic_threshold(y, scores)
        self.assertEqual(cutoff, 0.90)
        diagnostics = t.score_diagnostics(y, scores)
        self.assertEqual(diagnostics["best_nonempty_operating_point_diagnostic_only"]["precision"], 0.0)
        self.assertIsNotNone(diagnostics["roc_auc"])

    def test_evaluate_none_threshold_is_explicit_all_abstain_diagnostic(self):
        rows = [self.row("q1", 1, True), self.row("q1", 0, True)]
        result = t.evaluate(rows, np.array([1, 0]), np.array([0.8, 0.2]), None)
        self.assertEqual(result["tp"], 0)
        self.assertEqual(result["false_abstention_groups"], 1)

    def test_epoch_batches_are_deterministic_and_resume_by_cursor(self):
        full = list(t.epoch_batches(23, 17, 4, batch_size=5))
        resumed = list(t.epoch_batches(23, 17, 4, batch_size=5))[2:]
        self.assertEqual([x.tolist() for x in full[2:]], [x.tolist() for x in resumed])
        self.assertEqual(sum(len(batch) for batch in full), 23)
        self.assertEqual(len(set(int(i) for batch in full for i in batch)), 23)

    def test_checkpoint_state_records_mid_epoch_cursor(self):
        classifier = t.SGDClassifier(loss="log_loss")
        state = t.checkpoint_state(classifier, "abc", 17, "", 2, 6, 2, 8, "prepared")
        self.assertEqual(state["completed_epochs"], 2)
        self.assertEqual(state["epoch_in_progress"], 2)
        self.assertEqual(state["completed_batches_in_epoch"], 8)
        self.assertEqual(state["data_sha256"], "abc")

    def test_resume_cursor_only_restores_matching_plan_and_dataset(self):
        old = {
            "training_plan_sha256": t.TRAINING_PLAN,
            "data_sha256": "same-data",
            "completed_epochs": 3,
            "epoch_in_progress": 3,
            "completed_batches_in_epoch": 8
        }
        self.assertEqual(t.checkpoint_resume_cursor(old, "same-data"), (3, 3, 8, True))
        with self.assertRaises(ValueError):
            t.checkpoint_resume_cursor(old, "different-data")

    def test_incompatible_checkpoint_is_warm_start_not_cursor_resume(self):
        old = {
            "training_plan_sha256": "older-training-plan",
            "data_sha256": "older-data",
            "completed_epochs": 9,
            "epoch_in_progress": 9,
            "completed_batches_in_epoch": 5
        }
        self.assertEqual(t.checkpoint_resume_cursor(old, "new-data"), (0, 0, 0, False))

    def test_rejects_malformed_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"bad.jsonl"
            path.write_text(json.dumps({"query":"missing fields"})+"\n",encoding="utf-8")
            with self.assertRaises(ValueError):
                t.load_examples(path)

if __name__ == "__main__":
    unittest.main()
