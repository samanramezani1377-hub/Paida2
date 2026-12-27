import tempfile
import unittest
from pathlib import Path

from build_host_pagerank import compute_pagerank, normalize_host, source_edges


class HostPageRankTests(unittest.TestCase):
    def test_normalizes_www_and_case(self):
        self.assertEqual(normalize_host("WWW.Example.IR."), "example.ir")

    def test_scores_are_deterministic_bounded_and_reward_inbound_links(self):
        edges = [
            ("trusted-a.ir", "target.ir"),
            ("trusted-b.ir", "target.ir"),
            ("target.ir", "leaf.ir"),
            ("www.trusted-a.ir", "target.ir"),
            ("trusted-a.ir", "target.ir"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            first = compute_pagerank(Path(directory) / "first.sqlite", edges, iterations=40)
            second = compute_pagerank(Path(directory) / "second.sqlite", edges, iterations=40)
        self.assertEqual(first["scores"], second["scores"])
        self.assertEqual(first["node_count"], 4)
        self.assertEqual(set(first["scores"]), {"trusted-a.ir", "trusted-b.ir", "target.ir", "leaf.ir"})
        self.assertEqual(first["edge_count"], 3)
        self.assertAlmostEqual(max(first["scores"].values()), 1.0, places=12)
        self.assertGreater(first["scores"]["target.ir"], first["scores"]["trusted-a.ir"])
        self.assertTrue(all(0.0 <= score <= 1.0 for score in first["scores"].values()))

    def test_source_query_escapes_literal_percent_for_psycopg(self):
        class Cursor:
            def __init__(self):
                self.query = None
                self.params = None

            def execute(self, query, params):
                self.query = query
                self.params = params

            def fetchmany(self, _size):
                return []

            def close(self):
                pass

        class Connection:
            def __init__(self):
                self.cursor_instance = Cursor()

            def cursor(self, name):
                self.name = name
                return self.cursor_instance

        connection = Connection()
        self.assertEqual(list(source_edges(connection)), [])
        self.assertEqual(connection.name, "pagerank_host_edges")
        self.assertEqual(connection.cursor_instance.query.count("LIKE 'www.%%'"), 4)
        self.assertEqual(connection.cursor_instance.params, (15552000,))

    def test_empty_graph_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "graph is empty"):
                compute_pagerank(Path(directory) / "empty.sqlite", [])


if __name__ == "__main__":
    unittest.main()
