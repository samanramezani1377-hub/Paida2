import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import psycopg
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

    def test_source_query_avoids_percent_placeholders_in_literal_host_patterns(self):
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
        self.assertEqual(connection.cursor_instance.query.count("%s"), 1)
        self.assertNotIn("%%", connection.cursor_instance.query)
        self.assertEqual(connection.cursor_instance.query.count("left(hl.source,4)='www.'"), 2)
        self.assertEqual(connection.cursor_instance.query.count("left(hl.target,4)='www.'"), 2)
        self.assertEqual(connection.cursor_instance.params, (15552000,))


    @unittest.skipUnless(os.environ.get("PAIDA_TEST_DATABASE_URL"),
                         "PAIDA_TEST_DATABASE_URL is required for PostgreSQL integration test")
    def test_source_edges_executes_against_real_postgres_and_applies_source_policy(self):
        token = uuid.uuid4().hex[:12]
        trusted = f"pagerank-trusted-{token}.example"
        low_spam = f"pagerank-lowspam-{token}.example"
        spammy = f"pagerank-spammy-{token}.example"
        excluded = f"pagerank-backlink-{token}.example"
        untrusted = f"pagerank-untrusted-{token}.example"
        targets = [f"pagerank-target-{token}-{i}.example" for i in range(6)]
        now = int(time.time())
        fixtures = [
            (trusted, targets[0]),
            (low_spam, targets[1]),
            (spammy, targets[2]),
            (excluded, targets[3]),
            (untrusted, targets[4]),
            (low_spam, targets[5]),
            (f"www.{trusted}", f"www.{targets[0]}"),
        ]
        with psycopg.connect(os.environ["PAIDA_TEST_DATABASE_URL"]) as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO judge_snapshot.trusted_hosts(host) VALUES (%s)",
                    (trusted,),
                )
                conn.execute(
                    """INSERT INTO judge_snapshot.site_ratings
                       (host,spam,quality,pages,trust,distrust,copied)
                       VALUES (%s,10,80,10,0,0,0), (%s,99,20,10,0,0,0),
                              (%s,10,80,10,0,0,0)""",
                    (low_spam, spammy, excluded),
                )
                for index, (source, target) in enumerate(fixtures):
                    pair_hash = hashlib.sha256((source + "|" + target).encode()).digest()
                    last_seen = now - 15552000 - 3600 if index == 5 else now
                    conn.execute(
                        """INSERT INTO judge_snapshot.host_links
                           (source,target,last_seen,pair_hash) VALUES (%s,%s,%s,%s)""",
                        (source, target, last_seen, pair_hash),
                    )
                rows = list(source_edges(conn))
                with tempfile.TemporaryDirectory() as directory:
                    result = compute_pagerank(
                        Path(directory) / "integration.sqlite", rows, iterations=40
                    )
                self.assertIn((trusted, targets[0]), rows)
                self.assertIn((low_spam, targets[1]), rows)
                self.assertNotIn((spammy, targets[2]), rows)
                self.assertNotIn((excluded, targets[3]), rows)
                self.assertNotIn((untrusted, targets[4]), rows)
                self.assertNotIn((low_spam, targets[5]), rows)  # outside six-month lookback
                self.assertEqual(result["edge_count"], 2)
                self.assertEqual(result["node_count"], 4)
                # Keep the shared CI database clean after this integration test.
                conn.execute(
                    "DELETE FROM judge_snapshot.host_links WHERE source = ANY(%s)",
                    (list({source for source, _ in fixtures}),),
                )
                conn.execute(
                    "DELETE FROM judge_snapshot.trusted_hosts WHERE host = %s",
                    (trusted,),
                )
                conn.execute(
                    "DELETE FROM judge_snapshot.site_ratings WHERE host = ANY(%s)",
                    ([low_spam, spammy, excluded],),
                )

    def test_invalid_damping_values_are_rejected(self):
        for damping in (0.0, 1.0, -0.1, 1.1, float("nan"), float("inf")):
            with self.subTest(damping=damping), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, "damping"):
                    compute_pagerank(
                        Path(directory) / "invalid.sqlite",
                        [("a.example", "b.example")],
                        damping=damping,
                    )

    def test_duplicate_www_aliases_and_self_links_are_normalized_and_deduplicated(self):
        edges = [
            ("WWW.Example.IR.", "target.ir"),
            ("example.ir", "TARGET.IR."),
            ("target.ir", "target.ir"),
            ("target.ir", "www.target.ir"),
            ("other.ir", "target.ir"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = compute_pagerank(Path(directory) / "normalized.sqlite", edges, iterations=40)
        self.assertEqual(result["edge_count"], 2)
        self.assertEqual(result["node_count"], 3)
        self.assertEqual(set(result["scores"]), {"example.ir", "target.ir", "other.ir"})
        self.assertAlmostEqual(max(result["scores"].values()), 1.0, places=12)

    def test_iteration_limit_is_respected(self):
        with tempfile.TemporaryDirectory() as directory:
            result = compute_pagerank(
                Path(directory) / "bounded.sqlite",
                [("a.example", "b.example"), ("b.example", "c.example")],
                iterations=1,
                tolerance=0.0,
            )
        self.assertEqual(result["iterations"], 1)

    @unittest.skipUnless(os.environ.get("PAIDA_TEST_DATABASE_URL"),
                         "PAIDA_TEST_DATABASE_URL is required for CLI integration test")
    def test_cli_builds_snapshot_bound_json_projection_end_to_end(self):
        token = uuid.uuid4().hex[:12]
        snapshot_id = f"pagerank-ci-{token}"
        host = f"pagerank-cli-{token}.example"
        target = f"pagerank-cli-target-{token}.example"
        pair_hash = hashlib.sha256((host + "|" + target).encode()).digest()
        database_url = os.environ["PAIDA_TEST_DATABASE_URL"]

        with psycopg.connect(database_url) as conn:
            with conn.transaction():
                conn.execute(
                    """INSERT INTO judge_snapshot.snapshot_imports
                       (snapshot_id,import_status,source_artifacts,row_counts,source_summary,completed_at)
                       VALUES (%s,'complete','{}'::jsonb,'{}'::jsonb,'{}'::jsonb,now())""",
                    (snapshot_id,),
                )
                conn.execute(
                    "INSERT INTO judge_snapshot.trusted_hosts(host) VALUES (%s)",
                    (host,),
                )
                conn.execute(
                    """INSERT INTO judge_snapshot.host_links
                       (source,target,last_seen,pair_hash) VALUES (%s,%s,%s,%s)""",
                    (host, target, int(time.time()), pair_hash),
                )

        try:
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "pagerank.json"
                work_db = Path(directory) / "pagerank-work.sqlite"
                script = Path(__file__).with_name("build_host_pagerank.py")
                completed = subprocess.run(
                    [
                        sys.executable, str(script),
                        "--database-url", database_url,
                        "--output", str(output),
                        "--work-db", str(work_db),
                        "--iterations", "40",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
                payload = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(payload["snapshot_id"], snapshot_id)
                self.assertEqual(payload["algorithm"], "host-pagerank-v1")
                self.assertEqual(payload["node_count"], 2)
                self.assertEqual(payload["edge_count"], 1)
                self.assertEqual(set(payload["scores"]), {host, target})
                self.assertAlmostEqual(max(payload["scores"].values()), 1.0, places=12)
                self.assertFalse(work_db.exists())
        finally:
            with psycopg.connect(database_url) as conn:
                with conn.transaction():
                    conn.execute(
                        "DELETE FROM judge_snapshot.host_links WHERE pair_hash=%s",
                        (pair_hash,),
                    )
                    conn.execute(
                        "DELETE FROM judge_snapshot.trusted_hosts WHERE host=%s",
                        (host,),
                    )
                    conn.execute(
                        "DELETE FROM judge_snapshot.snapshot_imports WHERE snapshot_id=%s",
                        (snapshot_id,),
                    )

    def test_empty_graph_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "graph is empty"):
                compute_pagerank(Path(directory) / "empty.sqlite", [])


if __name__ == "__main__":
    unittest.main()
