#!/usr/bin/env python3
"""Seed a small synthetic snapshot so CI can run the real index build end to end."""
import hashlib
import os
import time

import psycopg
import zstandard
from psycopg.types.json import Jsonb

PAGES = 150


def digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).digest()


def main():
    now = int(time.time())
    compressor = zstandard.ZstdCompressor()
    # Long enough to exceed the model's token limit, with a control character inside.
    body = "این یک متن ساختگی فارسی برای آزمون ساخت ایندکس است. \x01 " * 200
    hosts = ["example.test", "www.other.test", "third.test"]
    with psycopg.connect(os.environ["PAIDA_DATABASE_URL"]) as conn:
        def run(sql, *values):
            conn.execute(sql, values)

        run("INSERT INTO judge_snapshot.snapshot_imports(snapshot_id,import_status,source_artifacts,completed_at)"
            " VALUES (%s,'complete',%s,now())", "ci", Jsonb({}))
        run("INSERT INTO judge_snapshot.spam_audit_summary(snapshot_id,report) VALUES (%s,%s)", "ci", Jsonb({}))
        run("INSERT INTO judge_snapshot.spam_page_reviews VALUES (%s,1,%s)", "ci", Jsonb({}))
        run("INSERT INTO judge_snapshot.trusted_hosts VALUES (%s)", hosts[0])
        for host in hosts:
            bare = host.removeprefix("www.")
            run("INSERT INTO judge_snapshot.site_ratings VALUES (%s,1,60,10,1,0,0)", bare)
            run("INSERT INTO judge_snapshot.hosts(host,availability,checked_at) VALUES (%s,'ok',%s)", bare, now)
        for source in hosts:
            for target in hosts:
                if source != target:
                    run("INSERT INTO judge_snapshot.host_links VALUES (%s,%s,%s,%s)",
                        target, source, now, digest(source, target))
        for number in range(PAGES):
            host = hosts[number % len(hosts)]
            url = f"https://{host}/page-{number:04d}"
            run("INSERT INTO judge_snapshot.pages(url,host,fetched_at,title,description,body_z,published_at,"
                "spam_score,quality_score,score_version,signals,simhash,signals_version)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,5,70,3,%s,%s,2)",
                url, host, now, f"صفحه آزمایشی {number}", "توضیح ساختگی",
                compressor.compress(body.encode()), now, bytes([1]), number)
            run("INSERT INTO judge_snapshot.anchor_observations VALUES (%s,%s,%s,%s,%s,%s)",
                url, "https://example.test/", hosts[0], "پیوند آزمایشی", now, digest("anchor", url))
            run("INSERT INTO judge_snapshot.media_crawl_pages VALUES (%s,%s,0,1,%s,0)", url, host, now)
            run("INSERT INTO judge_snapshot.media_images(image_url,page_url,alt,title,width,height,last_seen,pair_hash)"
                " VALUES (%s,%s,'تصویر','عنوان',640,480,%s,%s)", url + ".jpg", url, now, digest("image", url))
            run("INSERT INTO judge_snapshot.media_videos(video_url,page_url,title,duration,last_seen,pair_hash)"
                " VALUES (%s,%s,'ویدئو','60',%s,%s)", url + ".mp4", url, now, digest("video", url))
    print(f"seeded {PAGES} pages")


if __name__ == "__main__":
    main()
