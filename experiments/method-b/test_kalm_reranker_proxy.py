import math
import unittest

from kalm_reranker_proxy import decode_pair_request, encode_probability


class KaLMProxyContractTests(unittest.TestCase):
    def test_probability_encoding_is_reversible_for_rust_adapter(self):
        for probability in (0.0, 0.25, 0.5, 0.9, 1.0):
            encoded = encode_probability(probability)
            decoded = (encoded - 0.45) / 0.45
            self.assertAlmostEqual(decoded, probability)
            self.assertLessEqual(encoded * encoded, 1.0)

    def test_query_and_passages_are_detected_as_one_pair_batch(self):
        result = decode_pair_request(
            ["query: پایتخت ژاپن چیست؟", "passage: پایتخت ژاپن توکیو است."],
            None,
        )
        self.assertEqual(
            result,
            ("پایتخت ژاپن چیست؟", ["پایتخت ژاپن توکیو است."], True),
        )

    def test_following_passage_chunk_reuses_current_query(self):
        result = decode_pair_request(["passage: سند دوم"], "سؤال فعلی")
        self.assertEqual(result, ("سؤال فعلی", ["سند دوم"], False))

    def test_unpaired_passages_fall_back_to_e5(self):
        self.assertIsNone(decode_pair_request(["passage: سند"], None))


if __name__ == "__main__":
    unittest.main()
