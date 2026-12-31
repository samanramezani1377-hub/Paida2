import tempfile
import unittest
from pathlib import Path

import lightgbm as lgb
import numpy as np
import train_lightgbm_answer_quality as t
import direct_answer_proxy as proxy


class LightGBMAnswerQualityTests(unittest.TestCase):
    def row(self, case, label, answerable, split="train"):
        return {"case_id": case, "query": "سؤال نمونه", "text": "متن نمونه برای آزمون",
                "label": label, "answerable": answerable, "split": split}

    def test_feature_layout_is_frozen_e5_pair_features(self):
        q = np.ones(384, dtype=np.float32)
        p = np.full(384, 2.0, dtype=np.float32)
        x, y = t.features([self.row("q1", 1, True)],
                          {"query: سؤال نمونه": q, "passage: متن نمونه برای آزمون": p})
        self.assertEqual(x.shape, (1, 1537))
        self.assertEqual(y.tolist(), [1])
        np.testing.assert_array_equal(x[0, :384], q)
        np.testing.assert_array_equal(x[0, 384:768], p)
        np.testing.assert_array_equal(x[0, 768:1152], np.ones(384))
        np.testing.assert_array_equal(x[0, 1152:1536], np.full(384, 2.0))
        self.assertAlmostEqual(float(x[0, -1]), 1.0, places=6)

    def test_threshold_requires_target_precision(self):
        y = np.asarray([1, 1, 0, 0])
        self.assertAlmostEqual(t.choose_threshold(y, np.asarray([.9, .8, .7, .1]), .9), .8)
        self.assertIsNone(t.choose_threshold(y, np.asarray([.4, .3, .9, .8]), .9))

    def test_group_metrics_distinguish_false_answers_and_abstentions(self):
        rows = [self.row("q1", 1, True), self.row("q1", 0, True),
                self.row("q2", 0, False), self.row("q3", 0, False)]
        result = t.evaluate(rows, np.asarray([1, 0, 0, 0]),
                            np.asarray([.1, .9, .2, .95]), .5)
        self.assertEqual(result["false_abstention_groups"], 1)
        self.assertEqual(result["false_answer_groups"], 1)

    def test_small_lightgbm_model_supports_pair_feature_inference(self):
        rng = np.random.default_rng(7)
        x = rng.normal(size=(80, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 40)
        model = lgb.LGBMClassifier(n_estimators=5, num_leaves=3, verbosity=-1, n_jobs=1)
        model.fit(x, y)
        self.assertEqual(model.predict_proba(x[:4])[:, 1].shape, (4,))

    def test_proxy_accepts_a_calibrated_lightgbm_checkpoint(self):
        rng = np.random.default_rng(9)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        classifier, threshold = proxy.validate_checkpoint_state({
            "version": 1, "family": "lightgbm_direct_answer", "classifier_type": "lightgbm",
            "model": t.MODEL, "feature_dimension": 1537, "classifier": model,
            "phase": "complete", "fitted": True, "deployment_threshold": .5,
        })
        self.assertEqual(classifier.predict_proba(x[:2]).shape, (2, 2))
        self.assertEqual(threshold, .5)

    def test_proxy_rejects_uncalibrated_lightgbm_checkpoint(self):
        with self.assertRaisesRegex(ValueError, "successfully calibrated"):
            proxy.validate_checkpoint_state({
                "version": 1, "family": "lightgbm_direct_answer", "classifier_type": "lightgbm",
                "model": t.MODEL, "feature_dimension": 1537, "classifier": object(),
                "phase": "calibration_failed", "fitted": True, "deployment_threshold": None,
            })

    def test_atomic_checkpoint_round_trip(self):
        rng = np.random.default_rng(11)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        state = {"version": 1, "family": "lightgbm_direct_answer", "classifier_type": "lightgbm",
                 "model": t.MODEL, "feature_dimension": t.FEATURE_DIM, "classifier": model,
                 "phase": "complete", "fitted": True, "deployment_threshold": .5}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.joblib"
            t.atomic_dump(state, path)
            import joblib
            restored = joblib.load(path)
            self.assertEqual(restored["classifier_type"], "lightgbm")
            self.assertEqual(restored["classifier"].predict_proba(x[:2]).shape, (2, 2))


if __name__ == "__main__":
    unittest.main()
