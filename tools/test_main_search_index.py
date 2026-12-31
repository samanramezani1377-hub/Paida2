import os
import signal
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from build_main_search_index import (
    drive_pipeline,
    legacy_authority_multiplier,
    legacy_spam_rank_factor,
    legacy_spam_components,
    page_document,
    read_state,
    runner_resource_profile,
    request_graceful_shutdown,
    shutdown_requested,
    write_state,
)
import judge_text
from judge_text import index_stem_text, index_text, query_terms, surface_text


class MainSearchIndexSignalTests(unittest.TestCase):
    def test_runner_profile_respects_explicit_bounded_overrides(self):
        with patch.dict(os.environ, {
            "PAIDA_INDEX_BATCH_SIZE": "48",
            "PAIDA_INDEX_FEED_WORKERS": "12",
            "PAIDA_INDEX_EMBED_WORKERS": "3",
        }):
            profile = runner_resource_profile()
        self.assertEqual(profile["batch_size"], 48)
        self.assertEqual(profile["feed_workers"], 12)
        self.assertEqual(profile["embedding_workers"], 3)
        self.assertIn("disk_free_bytes", profile)
        with patch.dict(os.environ, {
            "PAIDA_INDEX_BATCH_SIZE": "999",
            "PAIDA_INDEX_FEED_WORKERS": "999",
            "PAIDA_INDEX_EMBED_WORKERS": "999",
        }):
            bounded = runner_resource_profile()
        self.assertEqual(bounded["batch_size"], 128)
        self.assertEqual(bounded["feed_workers"], 128)
        self.assertEqual(bounded["embedding_workers"], 16)

    def test_checkpoint_is_atomic_and_rejects_other_build_fingerprints(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "index-state.json"
            state = read_state(path, "snapshot-a")
            write_state(path, state)
            restored = read_state(path, "snapshot-a")
            self.assertEqual(restored["snapshot_id"], "snapshot-a")
            self.assertEqual(restored["checkpoint_sequence"], 1)
            self.assertIn("checkpoint_written_at", restored)
            self.assertFalse(path.with_suffix(".json.tmp").exists())
            state["build_fingerprint"] = "incompatible"
            write_state(path, state)
            with self.assertRaisesRegex(RuntimeError, "incompatible"):
                read_state(path, "snapshot-a")

    def test_sigterm_requests_shutdown_without_advancing_unconfirmed_batches(self):
        with patch("build_main_search_index._SHUTDOWN_REQUESTED", False):
            request_graceful_shutdown(signal.SIGTERM, None)
            self.assertTrue(shutdown_requested())

    def test_spam_factor_matches_paida1_weighting_and_trusted_override(self):
        ordinary = legacy_spam_rank_factor(
            "example.ir", 90, 80, 40, 30, False
        )
        trusted = legacy_spam_rank_factor(
            "example.ir", 90, 80, 40, 30, True
        )
        self.assertGreater(trusted, ordinary)
        self.assertAlmostEqual(
            legacy_spam_rank_factor("ordinary.ir", 0, 0, 50, 50, False),
            1.0,
        )

    def test_spam_and_quality_components_are_independently_exposed(self):
        spam, quality = legacy_spam_components("example.ir", 90, 80, 40, 30, False)
        self.assertLess(spam, 1.0)
        self.assertLess(quality, 1.0)
        self.assertAlmostEqual(
            legacy_spam_rank_factor("example.ir", 90, 80, 40, 30, False),
            spam * quality,
        )
        trusted_spam, _ = legacy_spam_components(
            "example.ir", 90, 80, 40, 30, True, trust_override=False
        )
        self.assertEqual(spam, trusted_spam)

    def test_unscored_known_spam_host_gets_legacy_penalty(self):
        self.assertLess(
            legacy_spam_rank_factor("1xbet-example.test", None, 0, 50, 50),
            legacy_spam_rank_factor("ordinary.test", None, 0, 50, 50),
        )
        self.assertFalse(
            legacy_spam_rank_factor("specialis.example", None, 0, 50, 50) < 1.0
        )

    def test_link_authority_uses_paida1_multiplier_and_cap(self):
        self.assertEqual(legacy_authority_multiplier(0), 1.0)
        self.assertGreater(legacy_authority_multiplier(5), 1.0)
        self.assertEqual(legacy_authority_multiplier(10**9), 1.6)

    def test_page_document_carries_spam_site_link_and_anchor_signals(self):
        row = (
            "https://example.ir/page", "example.ir", "کاربران", "توضیح",
            b"compressed", None, 123, 80, 20, 42,
            0.7, 10, 70, 2, 3, 100, False, "healthy", 120,
            "0102030405060708", 4, "لینک ورودی معتبر", 3, 2,
        )
        doc = page_document(row, "متن فارسی برای تست", [0.0] * 384, 0.73)["fields"]
        self.assertEqual(doc["spam_signals"], list(bytes.fromhex("0102030405060708")))
        self.assertEqual(doc["inbound_sites"], 4)
        self.assertEqual(doc["pagerank"], 0.73)
        self.assertGreaterEqual(doc["spam_penalty_factor"], 0.0)
        self.assertGreater(doc["quality_factor"], 0.0)
        self.assertEqual(doc["authority_multiplier"], legacy_authority_multiplier(4))
        self.assertIn("لینک", doc["anchor"])
        self.assertEqual(doc["availability"], "healthy")
        self.assertEqual(doc["body_preview"], "متن فارسی برای تست")
        self.assertEqual(doc["spam_score_version"], 3)
        self.assertEqual(doc["spam_signals_version"], 2)
        self.assertIn("example", doc["domain"])
        self.assertIn("کاربر", doc["title"].split())
        self.assertEqual(doc["title_surface"], "کاربران")

    def test_persian_analyzer_keeps_surface_stem_and_compound_parts(self):
        indexed = index_text("کاربران دست‌دوم")
        for term in ("کاربران", "کاربر", "دستدوم", "دست", "دوم"):
            self.assertIn(term, indexed.split())
        self.assertEqual(query_terms("می‌روم"), ["میرو"])
        self.assertEqual(query_terms("می روم"), ["میرو"])
        self.assertEqual(index_stem_text("کاربران کتاب‌ها"), "کاربر کتاب")
        self.assertEqual(surface_text("کاربران کتاب‌ها"), "کاربران کتابها")

    def test_repeated_terms_preserve_bm25_term_frequency(self):
        self.assertEqual(index_stem_text("کتاب کتاب کتاب"), "کتاب کتاب کتاب")
        self.assertEqual(surface_text("کتاب‌ها کتاب‌ها کتاب‌ها"), "کتابها کتابها کتابها")
        self.assertEqual(index_text("کتاب‌ها کتاب‌ها"), "کتابها کتاب کتابها کتاب")
        self.assertEqual(index_stem_text("دست‌دوم دست‌دوم"),
                         "دستدوم دست دوم دستدوم دست دوم")

    def test_cached_analyzer_matches_uncached_rules(self):
        sample = "".join(chr(c) for c in range(0x3000)) + " می‌روم کتاب ها كاربران ۱۴۰۴ ـ"
        self.assertEqual(
            sample.translate(judge_text._CHAR_TABLE),
            "".join(judge_text._map_char(ch) for ch in sample),
        )
        for word in judge_text._words(sample):
            self.assertEqual(judge_text._stem(word), judge_text._stem.__wrapped__(word))


class PipelineTests(unittest.TestCase):
    def run_pipeline(self, feed_ready):
        source = list(range(6))
        pending, inflight = [], set()
        with ThreadPoolExecutor(max_workers=2) as pool:
            def queue_next():
                value = source.pop(0)
                future = pool.submit(lambda v=value: v)
                pending.append((value, future, 0.0))
                inflight.add(future)
            drive_pipeline(pending, inflight, lambda: bool(source), queue_next,
                           feed_ready, {"embedding_wait_seconds": 0.0})

    def test_batches_are_fed_in_source_order(self):
        fed = []
        self.run_pipeline(lambda value, future, submitted: fed.append(value))
        self.assertEqual(fed, list(range(6)))

    def test_nothing_is_fed_after_a_failed_batch(self):
        fed = []

        def feed_ready(value, future, submitted):
            if value == 2:
                raise RuntimeError("feed failed")
            fed.append(value)

        with self.assertRaisesRegex(RuntimeError, "feed failed"):
            self.run_pipeline(feed_ready)
        self.assertEqual(fed, [0, 1])


if __name__ == "__main__":
    unittest.main()
