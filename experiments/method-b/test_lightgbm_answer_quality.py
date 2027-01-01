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

    def test_bootstrap_dataset_version_is_added_only_once(self):
        base = [self.row("base", 0, False)]
        bootstrap = [self.row("curated", 1, True)]
        first, hashes, added = t.select_unseen_bootstrap_rows(base, bootstrap, "sha-v1", [])
        self.assertEqual(added, 1)
        self.assertEqual(len(first), 2)
        second, hashes2, added2 = t.select_unseen_bootstrap_rows(base, bootstrap, "sha-v1", hashes)
        self.assertEqual(added2, 0)
        self.assertEqual(len(second), 1)
        self.assertEqual(hashes2, ["sha-v1"])

    def test_new_bootstrap_version_is_added_once_and_validation_is_forbidden(self):
        base = [self.row("base", 0, False)]
        bootstrap = [self.row("curated-v2", 1, True)]
        rows, hashes, added = t.select_unseen_bootstrap_rows(base, bootstrap, "sha-v2", ["sha-v1"])
        self.assertEqual(added, 1)
        self.assertEqual(hashes, ["sha-v1", "sha-v2"])
        invalid = [self.row("bad", 1, True, split="validation")]
        with self.assertRaisesRegex(ValueError, "training rows only"):
            t.select_unseen_bootstrap_rows(base, invalid, "sha-v3", hashes)

    def test_multiple_bootstrap_versions_are_each_added_once(self):
        base = [self.row("base", 0, False)]
        first = [self.row("curated-v1", 1, True)]
        second = [self.row("curated-v2", 1, True)]
        rows, hashes, added_first = t.select_unseen_bootstrap_rows(base, first, "sha-v1", [])
        rows, hashes, added_second = t.select_unseen_bootstrap_rows(rows, second, "sha-v2", hashes)
        self.assertEqual(added_first + added_second, 2)
        self.assertEqual(len(rows), 3)
        rows_again, hashes_again, added_again = t.select_unseen_bootstrap_rows(
            base, first, "sha-v1", hashes)
        rows_again, hashes_again, added_again_v2 = t.select_unseen_bootstrap_rows(
            rows_again, second, "sha-v2", hashes_again)
        self.assertEqual(added_again + added_again_v2, 0)
        self.assertEqual(len(rows_again), 1)
        self.assertEqual(hashes_again, ["sha-v1", "sha-v2"])

    def test_replay_buffer_is_deterministic_stratified_and_group_complete(self):
        rows = []
        for answerable in (True, False):
            for group_index in range(10):
                case = f"{answerable}-{group_index}"
                rows.extend([
                    self.row(case, 1 if answerable else 0, answerable),
                    self.row(case, 0, answerable),
                ])
        first = t.select_replay_rows(rows, seed=17, fraction=.2)
        second = t.select_replay_rows(rows, seed=17, fraction=.2)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 8)
        selected_groups = {}
        for row in first:
            selected_groups.setdefault(row["case_id"], []).append(row)
        self.assertEqual(len([g for g in selected_groups if g.startswith("True-")]), 2)
        self.assertEqual(len([g for g in selected_groups if g.startswith("False-")]), 2)
        self.assertTrue(all(len(group) == 2 for group in selected_groups.values()))

    def test_default_replay_uses_the_complete_group_history(self):
        rows = []
        for i in range(7):
            rows.extend([self.row(f"base-{i}", 1, True),
                         self.row(f"base-{i}", 0, True)])
        replay = t.select_replay_rows(rows, seed=41)
        self.assertEqual(replay, rows)

    def test_v5_checkpoint_is_accepted_as_legacy_warm_start(self):
        rng = np.random.default_rng(39)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, objective="binary",
                                   num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        state = {
            "version": t.CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
            "classifier_type": "lightgbm", "model": t.MODEL,
            "embedding_dimension": t.DIM, "feature_dimension": t.FEATURE_DIM,
            "classifier": model,
            "training_plan": "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v5",
        }
        self.assertEqual(t.validate_resume_checkpoint(state), "legacy_checkpoint_warm_start")

    def test_legacy_v1_checkpoint_is_only_accepted_as_structural_warm_start(self):
        rng = np.random.default_rng(23)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, objective="binary",
                                   num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        state = {
            "version": t.CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
            "classifier_type": "lightgbm", "model": t.MODEL,
            "embedding_dimension": t.DIM, "feature_dimension": t.FEATURE_DIM,
            "classifier": model, "training_plan": "direct-answer-lightgbm-frozen-e5-v1",
        }
        self.assertEqual(t.validate_resume_checkpoint(state), "legacy_checkpoint_warm_start")
        state["feature_dimension"] = 384
        with self.assertRaisesRegex(ValueError, "structural/model compatibility"):
            t.validate_resume_checkpoint(state)

    def test_current_training_plan_checkpoint_is_exact_resume(self):
        rng = np.random.default_rng(29)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, objective="binary",
                                   num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        state = {
            "version": t.CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
            "classifier_type": "lightgbm", "model": t.MODEL,
            "embedding_dimension": t.DIM, "feature_dimension": t.FEATURE_DIM,
            "classifier": model, "training_plan": t.TRAINING_PLAN,
        }
        self.assertEqual(t.validate_resume_checkpoint(state), "same_plan_resume")

    def test_group_average_precision_scores_one_max_candidate_per_question(self):
        rows = [
            self.row("q1", 1, True), self.row("q1", 0, True),
            self.row("q2", 1, True), self.row("q2", 0, True),
            self.row("q3", 0, False), self.row("q3", 0, False),
            self.row("q4", 0, False),
        ]
        scores = np.asarray([.1, .95, .8, .2, .4, .3, .1])
        # q1 is ranked first by its maximum candidate score, then q2.
        self.assertAlmostEqual(t.group_average_precision(rows, scores), 1.0)

    def test_group_average_precision_rejects_inconsistent_group_labels(self):
        rows = [self.row("q1", 1, True), self.row("q1", 0, False)]
        with self.assertRaisesRegex(ValueError, "answerability label differs"):
            t.group_average_precision(rows, np.asarray([.8, .2]))

    def test_resumed_candidate_must_beat_baseline_group_ap(self):
        self.assertTrue(t.candidate_improves_baseline(None, .2))
        self.assertTrue(t.candidate_improves_baseline(.2, .2001))
        self.assertFalse(t.candidate_improves_baseline(.2, .2))
        self.assertFalse(t.candidate_improves_baseline(.2, .1999))

    def test_non_improving_candidate_does_not_consume_bootstrap_history(self):
        previous = {
            "bootstrap_dataset_hashes": ["old-hash"],
            "bootstrap_replay_rows": [self.row("old-replay", 1, True)],
        }
        hashes, replay = t.committed_bootstrap_history(
            previous, False, ["old-hash", "new-hash"],
            [self.row("old-replay", 1, True), self.row("new-replay", 0, False)])
        self.assertEqual(hashes, ["old-hash"])
        self.assertEqual(replay, previous["bootstrap_replay_rows"])

    def test_improved_candidate_commits_new_bootstrap_history(self):
        previous = {"bootstrap_dataset_hashes": ["old-hash"],
                    "bootstrap_replay_rows": [self.row("old-replay", 1, True)]}
        new_replay = [self.row("new-replay", 0, False)]
        hashes, replay = t.committed_bootstrap_history(
            previous, True, ["old-hash", "new-hash"], new_replay)
        self.assertEqual(hashes, ["old-hash", "new-hash"])
        self.assertEqual(replay, new_replay)

    def test_v3_checkpoint_is_accepted_as_legacy_warm_start(self):
        rng = np.random.default_rng(37)
        x = rng.normal(size=(40, 1537)).astype(np.float32)
        y = np.asarray([0, 1] * 20)
        model = lgb.LGBMClassifier(n_estimators=3, objective="binary",
                                   num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        state = {
            "version": t.CHECKPOINT_VERSION, "family": "lightgbm_direct_answer",
            "classifier_type": "lightgbm", "model": t.MODEL,
            "embedding_dimension": t.DIM, "feature_dimension": t.FEATURE_DIM,
            "classifier": model,
            "training_plan": "direct-answer-lightgbm-frozen-e5-question-cost-bootstrap-v3",
        }
        self.assertEqual(t.validate_resume_checkpoint(state), "legacy_checkpoint_warm_start")

    def test_validation_average_precision_metric_uses_ranking_and_maximizes(self):
        name, value, higher_is_better = t.validation_average_precision_metric(
            np.asarray([0, 1, 0, 1]), np.asarray([0.1, 0.9, 0.8, 0.2]))
        self.assertEqual(name, "validation_average_precision")
        self.assertAlmostEqual(value, 5.0 / 6.0)
        self.assertTrue(higher_is_better)
        with self.assertRaisesRegex(ValueError, "invalid validation"):
            t.validation_average_precision_metric(np.asarray([0, 1]), np.asarray([0.2]))

    def test_continuation_adds_requested_rounds_to_restored_booster(self):
        rng = np.random.default_rng(31)
        x = rng.normal(size=(80, 12))
        y = np.asarray([0, 1] * 40)
        previous = lgb.LGBMClassifier(n_estimators=3, objective="binary",
                                      num_leaves=3, verbosity=-1, n_jobs=1).fit(x, y)
        continued = lgb.LGBMClassifier(n_estimators=4, objective="binary", metric="None",
                                       num_leaves=3, verbosity=-1, n_jobs=1)
        continued.fit(x, y, init_model=previous.booster_)
        self.assertEqual(previous.booster_.num_trees(), 3)
        self.assertEqual(continued.booster_.num_trees(), 7)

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

    def test_threshold_minimizes_question_cost_subject_to_group_precision(self):
        rows = [
            self.row("q1", 1, True), self.row("q1", 0, True),
            self.row("q2", 1, True), self.row("q2", 0, True),
            self.row("q3", 0, False), self.row("q4", 0, False),
        ]
        scores = np.asarray([.9, .1, .8, .2, .7, .3])
        self.assertAlmostEqual(
            t.choose_cost_threshold(rows, scores, .9, 4.0, 10.0), .8)
        no_safe_threshold = np.asarray([.4, .1, .3, .2, .95, .9])
        self.assertIsNone(
            t.choose_cost_threshold(rows, no_safe_threshold, .9, 4.0, 10.0))

    def test_group_cost_weights_apply_costs_per_question_not_per_candidate(self):
        rows = [
            self.row("q1", 1, True), self.row("q1", 1, True),
            self.row("q1", 0, True), self.row("q1", 0, True),
            self.row("q2", 0, False), self.row("q2", 0, False),
        ]
        weights = t.build_group_cost_weights(rows, 4.0, 10.0, 1.0)
        # Normalization preserves the 4:10:10 group-bucket ratio.
        self.assertAlmostEqual(float(weights[:2].sum() / weights[2:4].sum()), .4)
        self.assertAlmostEqual(float(weights[2:4].sum() / weights[4:].sum()), 1.0)

    def test_bootstrap_groups_are_capped_by_question_cost_mass(self):
        rows = []
        for i in range(10):
            rows.extend([
                dict(self.row(f"base-{i}", 1, True), _training_source="base"),
                dict(self.row(f"base-{i}", 0, True), _training_source="base"),
            ])
        for i in range(20):
            rows.extend([
                dict(self.row(f"boot-{i}", 1, True), _training_source="bootstrap"),
                dict(self.row(f"boot-{i}", 0, True), _training_source="bootstrap"),
            ])
        multipliers = t.bootstrap_group_multipliers(
            rows, false_abstention_cost=4.0, wrong_answer_cost=10.0,
            positive_multiplier=2.0, base_mass_fraction=0.10)
        base_mass = sum(14.0 for key in multipliers if key.startswith("base-"))
        bootstrap_mass = sum(14.0 * multipliers[key] for key in multipliers
                             if key.startswith("boot-"))
        self.assertAlmostEqual(bootstrap_mass / base_mass, 0.10)

    def test_group_average_precision_report_includes_all_splits(self):
        rows_by_split = {
            "train": [self.row("tr1", 1, True), self.row("tr2", 0, False)],
            "validation": [self.row("va1", 1, True), self.row("va2", 0, False, "validation")],
            "test": [self.row("te1", 1, True), self.row("te2", 0, False, "test")],
        }
        indices = {"train": np.asarray([0, 1]), "validation": np.asarray([2, 3]),
                   "test": np.asarray([4, 5])}
        labels = np.asarray([1, 0, 1, 0, 1, 0])
        scores = {
            "train": np.asarray([.9, .1]),
            "validation": np.asarray([.8, .2]),
            "test": np.asarray([.7, .3]),
        }
        result = t.evaluate_model(rows_by_split, indices, labels, scores, .5, 4.0, 10.0)
        self.assertEqual(set(result["group_average_precision"]), {"train", "validation", "test"})
        self.assertEqual(result["group_average_precision"], {
            "train": 1.0, "validation": 1.0, "test": 1.0})

    def test_group_metrics_distinguish_wrong_answers_from_abstentions(self):
        rows = [self.row("q1", 1, True), self.row("q1", 0, True),
                self.row("q2", 0, False), self.row("q3", 0, False)]
        result = t.evaluate(rows, np.asarray([1, 0, 0, 0]),
                            np.asarray([.1, .1, .2, .95]), .5, 4.0, 10.0)
        self.assertEqual(result["false_abstention_groups"], 1)
        self.assertEqual(result["wrong_answer_groups"], 1)
        self.assertEqual(result["correct_abstention_groups"], 1)
        self.assertEqual(result["asymmetric_group_cost"], 14.0)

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
