"""Small end-to-end migration test for Paida crawl, media and spam artifacts."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import psycopg

from import_paida_snapshot import (
    import_main_database,
    import_media_database,
    import_spam_audit,
)


class SnapshotImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_url = os.environ.get("PAIDA_TEST_DATABASE_URL")
        if not cls.database_url:
            raise unittest.SkipTest("PAIDA_TEST_DATABASE_URL is not set")
        cls.pg = psycopg.connect(cls.database_url)
        cls.pg.execute("TRUNCATE judge_snapshot.snapshot_imports CASCADE")
        for table in (
            "spam_page_reviews", "spam_site_reviews", "spam_audit_summary",
            "media_manifest_image_changes", "media_manifest_video_changes", "media_manifest",
            "media_pending_image_changes", "media_pending_video_changes",
            "media_import_history", "media_producer_state", "media_source_meta",
            "media_videos", "media_images", "media_crawl_pages",
            "source_table_counts", "site_ratings", "site_spam", "news_backfill",
            "index_tombstones", "index_rebuild", "robots", "redirect_hops",
            "sitemap_runs", "turns", "foreign_hosts", "trusted_hosts",
            "anchor_observations", "anchors", "host_links", "hosts", "pages",
        ):
            cls.pg.execute(f"TRUNCATE judge_snapshot.{table} CASCADE")
        cls.pg.commit()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "pg", None):
            cls.pg.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="paida2-snapshot-test-")
        self.root = Path(self.temp.name)
        self.main_db = self.root / "paida.db"
        self.media_db = self.root / "images.db"
        self.manifest_path = self.root / "media-manifest.json"
        self.spam_dir = self.root / "spam-audit"
        self.spam_dir.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def make_main_db(self):
        db = sqlite3.connect(self.main_db)
        db.executescript("""
            CREATE TABLE urls(
                url TEXT PRIMARY KEY, host TEXT NOT NULL, depth INTEGER NOT NULL,
                next_fetch INTEGER NOT NULL, fetched_at INTEGER, status INTEGER,
                failures INTEGER NOT NULL, error TEXT, title TEXT, description TEXT,
                text_z BLOB, hash TEXT, dirty INTEGER NOT NULL, published INTEGER,
                news INTEGER NOT NULL, outbound_links INTEGER NOT NULL,
                text_chars INTEGER NOT NULL, spam INTEGER, quality INTEGER,
                ext_links INTEGER, score_v INTEGER, signals BLOB, simhash INTEGER,
                sig_v INTEGER
            );
            CREATE TABLE hosts(
                host TEXT PRIMARY KEY, seed INTEGER NOT NULL, discovery_state INTEGER NOT NULL,
                trial_requests INTEGER NOT NULL, availability TEXT NOT NULL,
                checked_at INTEGER, check_detail TEXT
            );
            CREATE TABLE host_links(target TEXT,source TEXT,last_seen INTEGER,PRIMARY KEY(target,source));
            CREATE TABLE anchors(target TEXT,source TEXT,text TEXT,PRIMARY KEY(target,source));
            CREATE TABLE anchor_observations(
                target TEXT,source_page TEXT,source TEXT,text TEXT,last_seen INTEGER,
                PRIMARY KEY(target,source_page)
            );
            CREATE TABLE trusted_hosts(host TEXT PRIMARY KEY);
            CREATE TABLE foreign_hosts(host TEXT PRIMARY KEY);
            CREATE TABLE turns(site TEXT PRIMARY KEY,turn INTEGER);
            CREATE TABLE sitemap_runs(host TEXT PRIMARY KEY,next_fetch INTEGER);
            CREATE TABLE redirect_hops(url TEXT PRIMARY KEY,hops INTEGER);
            CREATE TABLE robots(origin TEXT PRIMARY KEY,host TEXT,body BLOB,fetched_at INTEGER);
            CREATE TABLE index_rebuild(id INTEGER PRIMARY KEY,target_version TEXT,completed_version TEXT);
            CREATE TABLE index_tombstones(url TEXT PRIMARY KEY,created_at INTEGER NOT NULL);
            CREATE TABLE news_backfill(
                id INTEGER PRIMARY KEY,cursor_rowid INTEGER,max_rowid INTEGER,complete INTEGER
            );
            CREATE TABLE site_spam(host TEXT PRIMARY KEY,checked INTEGER,bad INTEGER);
            CREATE TABLE site_ratings(
                host TEXT PRIMARY KEY,spam REAL,quality REAL,pages INTEGER,
                trust REAL,distrust REAL,copied REAL
            );
        """)
        db.execute(
            "INSERT INTO urls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "https://example.ir/a", "example.ir", 1, 0, 1700000000, 200,
                0, None, "عنوان فارسی", "توضیح", b"compressed-body", "hash",
                0, 20000, 1, 2, 100, 4, 80, 1, 3, b"\x01", 123, 1,
            ),
        )
        db.execute("INSERT INTO hosts VALUES(?,?,?,?,?,?,?)",
                   ("example.ir", 1, 0, 0, "available", 1700000000, "ok"))
        db.execute("INSERT INTO host_links VALUES(?,?,?)",
                   ("target.ir", "example.ir", 1700000000))
        # Long composite URL keys used to exceed PostgreSQL's B-tree entry limit.
        long_target = "https://target.ir/" + ("t" * 1400)
        long_source = "https://source.ir/" + ("s" * 1400)
        db.execute("INSERT INTO anchors VALUES(?,?,?)",
                   (long_target, long_source, "عبارت لینک طولانی"))
        db.execute("INSERT INTO anchor_observations VALUES(?,?,?,?,?)",
                   ("https://target.ir/", "https://example.ir/a", "example.ir", "عبارت", 1700000000))
        db.execute("INSERT INTO trusted_hosts VALUES(?)", ("example.ir",))
        db.execute("INSERT INTO foreign_hosts VALUES(?)", ("foreign.example",))
        db.execute("INSERT INTO turns VALUES(?,?)", ("example.ir", 4))
        db.execute("INSERT INTO sitemap_runs VALUES(?,?)", ("example.ir", 1700000000))
        db.execute("INSERT INTO redirect_hops VALUES(?,?)",
                   ("https://example.ir/redirect", 2))
        db.execute("INSERT INTO robots VALUES(?,?,?,?)",
                   ("https://example.ir", "example.ir", b"User-agent: *", 1700000000))
        db.execute("INSERT INTO index_rebuild VALUES(?,?,?)", (1, "v2", "v1"))
        db.execute("INSERT INTO index_tombstones VALUES(?,?)",
                   ("https://example.ir/deleted", 1700000000))
        db.execute("INSERT INTO news_backfill VALUES(?,?,?,?)", (1, 10, 20, 0))
        db.execute("INSERT INTO site_spam VALUES(?,?,?)", ("example.ir", 1700000000, 0))
        db.execute("INSERT INTO site_ratings VALUES(?,?,?,?,?,?,?)",
                   ("example.ir", 2.0, 90.0, 1, 0.8, 0.1, 0.0))
        db.commit()
        db.close()

    def make_media_db(self):
        db = sqlite3.connect(self.media_db)
        db.executescript("""
            CREATE TABLE pages(
                url TEXT PRIMARY KEY,host TEXT NOT NULL,depth INTEGER NOT NULL,
                state INTEGER NOT NULL,last_seen INTEGER NOT NULL,retry_at INTEGER NOT NULL
            );
            CREATE TABLE images(
                image_url TEXT NOT NULL,page_url TEXT NOT NULL,alt TEXT NOT NULL,
                title TEXT NOT NULL,width INTEGER,height INTEGER,last_seen INTEGER NOT NULL,
                index_dirty INTEGER NOT NULL,PRIMARY KEY(image_url,page_url)
            );
            CREATE TABLE videos(
                video_url TEXT NOT NULL,page_url TEXT NOT NULL,title TEXT NOT NULL,
                description TEXT NOT NULL,thumbnail_url TEXT NOT NULL,duration TEXT NOT NULL,
                last_seen INTEGER NOT NULL,index_dirty INTEGER NOT NULL,
                PRIMARY KEY(video_url,page_url)
            );
            CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE producer_state(producer TEXT PRIMARY KEY,last_version INTEGER NOT NULL);
            CREATE TABLE imports(
                producer TEXT,version INTEGER,checksum TEXT,imported_at INTEGER,records INTEGER,
                PRIMARY KEY(producer,version)
            );
            CREATE TABLE changes(id INTEGER PRIMARY KEY,producer TEXT,record_json TEXT);
            CREATE TABLE video_changes(id INTEGER PRIMARY KEY,producer TEXT,record_json TEXT);
        """)
        db.execute("INSERT INTO pages VALUES(?,?,?,?,?,?)",
                   ("https://example.ir/a", "example.ir", 1, 1, 1700000000, 1700600000))
        db.execute("INSERT INTO images VALUES(?,?,?,?,?,?,?,?)",
                   ("https://cdn.example.ir/" + "i" * 1400, "https://example.ir/" + "p" * 1400,
                    "تصویر", "تصویر", 640, 480, 1700000000, 1))
        db.execute("INSERT INTO videos VALUES(?,?,?,?,?,?,?,?)",
                   ("https://cdn.example.ir/" + "v" * 1400, "https://example.ir/" + "q" * 1400,
                    "ویدئو", "توضیح ویدئو", "https://cdn.example.ir/thumb.jpg",
                    "00:20", 1700000000, 1))
        db.execute("INSERT INTO meta VALUES(?,?)", ("exported_change:github", "12"))
        db.execute("INSERT INTO producer_state VALUES(?,?)", ("github", 1))
        db.execute("INSERT INTO imports VALUES(?,?,?,?,?)",
                   ("github", 1, "checksum", 1700000000, 2))
        db.execute("INSERT INTO changes VALUES(?,?,?)", (13, "github", '{"image_url":"pending"}'))
        db.execute("INSERT INTO video_changes VALUES(?,?,?)", (14, "github", '{"video_url":"pending"}'))
        db.commit()
        db.close()

        records = [{
            "image_url": "https://cdn.example.ir/a.webp",
            "page_url": "https://example.ir/a",
            "alt": "تصویر",
            "title": "تصویر",
            "width": 640,
            "height": 480,
            "last_seen": 1700000000,
        }]
        videos = [{
            "video_url": "https://cdn.example.ir/a.mp4",
            "page_url": "https://example.ir/a",
            "title": "ویدئو",
            "description": "توضیح ویدئو",
            "thumbnail_url": "https://cdn.example.ir/thumb.jpg",
            "duration": "00:20",
            "last_seen": 1700000000,
        }]
        payload = [records, videos]
        checksum = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        bundle = {
            "manifest": {
                "dataset": "paida-images", "producer": "github",
                "version": 1, "parent_version": 0, "format_version": 1,
                "created_at": 1700000000, "records": 1, "video_records": 1,
                "checksum": checksum, "crawl_state": "complete",
            },
            "records": records,
            "videos": videos,
        }
        self.manifest_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

    def make_spam_audit(self):
        (self.spam_dir / "summary.json").write_text(
            json.dumps({
                "stored_pages": 1, "candidate_pages_for_manual_review": 1,
                "site_review_rows": 1,
            }),
            encoding="utf-8",
        )
        (self.spam_dir / "report.md").write_text("# Spam audit test\n", encoding="utf-8")
        for filename, headers, row in (
            ("page-review.csv", ["url", "spam", "quality"], ["https://example.ir/a", "0", "80"]),
            ("site-review.csv", ["host", "spam", "quality"], ["example.ir", "0", "90"]),
        ):
            with (self.spam_dir / filename).open("w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerow(row)

    def test_imports_crawler_media_and_spam_rows_without_touching_live_tables(self):
        self.make_main_db()
        self.make_media_db()
        self.make_spam_audit()

        main_counts = import_main_database(self.pg, self.main_db, 50)
        media_counts = import_media_database(self.pg, self.media_db, self.manifest_path, 50)
        summary, spam_counts = import_spam_audit(self.pg, self.spam_dir, "fixture-snapshot")

        self.assertEqual(main_counts["pages"], 1)
        self.assertEqual(main_counts["index_tombstones"], 1)
        self.assertEqual(main_counts["news_backfill"], 1)
        stored_anchor = self.pg.execute(
            "SELECT target, source FROM judge_snapshot.anchors"
        ).fetchone()
        self.assertTrue(stored_anchor[0].startswith("https://target.ir/"))
        self.assertTrue(stored_anchor[1].startswith("https://source.ir/"))
        self.assertGreater(len(stored_anchor[0].encode("utf-8")), 1400)
        self.assertGreater(len(stored_anchor[1].encode("utf-8")), 1400)
        self.assertEqual(media_counts["pages"], 1)
        self.assertEqual(media_counts["images"], 1)
        self.assertEqual(media_counts["videos"], 1)
        self.assertEqual(media_counts["changes"], 1)
        self.assertEqual(media_counts["video_changes"], 1)
        self.assertEqual(media_counts["manifest_records"], 1)
        self.assertEqual(media_counts["manifest_videos"], 1)
        self.assertEqual(spam_counts["spam_page_reviews"], 1)
        self.assertEqual(spam_counts["spam_site_reviews"], 1)
        self.assertEqual(summary["stored_pages"], 1)

        self.assertEqual(
            self.pg.execute("SELECT COUNT(*) FROM judge_snapshot.pages").fetchone()[0], 1
        )
        stored_image = self.pg.execute(
            "SELECT image_url, page_url FROM judge_snapshot.media_images"
        ).fetchone()
        stored_video = self.pg.execute(
            "SELECT video_url, page_url FROM judge_snapshot.media_videos"
        ).fetchone()
        self.assertGreater(len(stored_image[0].encode("utf-8")), 1400)
        self.assertGreater(len(stored_image[1].encode("utf-8")), 1400)
        self.assertGreater(len(stored_video[0].encode("utf-8")), 1400)
        self.assertGreater(len(stored_video[1].encode("utf-8")), 1400)
        self.assertEqual(
            self.pg.execute("SELECT COUNT(*) FROM judge_snapshot.media_images").fetchone()[0], 1
        )
        self.assertEqual(
            self.pg.execute("SELECT COUNT(*) FROM judge_snapshot.media_videos").fetchone()[0], 1
        )
        self.assertEqual(
            self.pg.execute("SELECT COUNT(*) FROM judge_snapshot.spam_audit_summary").fetchone()[0], 1
        )
        self.pg.commit()


if __name__ == "__main__":
    unittest.main()
