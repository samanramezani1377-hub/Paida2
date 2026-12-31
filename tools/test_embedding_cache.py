import io
import tempfile
import unittest
from pathlib import Path

import embedding_cache as ec


class EmbeddingCacheTests(unittest.TestCase):
    def test_key_matches_the_rust_engine(self):
        self.assertEqual(ec.input_hash("passage: سلام").hex(), "d1287b146170f9064fbb393ea2a9148fa2c0a31816f724b1adafbc86b9d7820f")

    def test_round_trip_and_export(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "v.sqlite"
            cache = ec.EmbeddingCache(path)
            key = ec.input_hash("passage: x")
            cache.put_many([(key, [0.5] * ec.DIMENSION)])
            cache.close()
            cache = ec.EmbeddingCache(path)
            self.assertEqual(cache.get_many([key])[key], [0.5] * ec.DIMENSION)
            cache.close()
            out = io.StringIO()
            ec.export(path, out)
            self.assertIn("\\\\x" + key.hex(), out.getvalue())


if __name__ == "__main__":
    unittest.main()
