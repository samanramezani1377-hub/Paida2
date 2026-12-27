#!/usr/bin/env python3
"""Feed synthetic documents to a freshly deployed Vespa and exercise every query shape."""
import time

import requests
from vespa.application import Vespa

from build_main_search_index import (DIMENSION, feed_batch, media_document, page_document,
                                     stable_id)

VESPA = "http://127.0.0.1:8080"
VECTOR = [1.0] + [0.0] * (DIMENSION - 1)
PROFILES = (
    "default", "hybrid", "bm25_only", "bm25_pagerank", "hybrid_no_pagerank",
    "hybrid_full_no_pagerank", "hybrid_full_no_spam", "hybrid_full_no_quality",
    "hybrid_full_no_trust", "hybrid_full_no_authority", "hybrid_full",
)


def feed_checked(doc_id, document):
    """Feed a document; on rejection, name the fields Vespa refuses one by one."""
    try:
        feed_batch(Vespa(url=VESPA), [(doc_id, document)],
                   {"feed_http_requests": 0, "feed_failures": 0, "feed_client_wall_seconds": 0.0})
    except RuntimeError as error:
        refused = []
        for name, value in document["fields"].items():
            response = requests.post(f"{VESPA}/document/v1/paida/paida/docid/probe-{name}",
                                     json={"fields": {name: value}}, timeout=60)
            if not response.ok:
                refused.append(f"{name}={str(value)[:60]!r}: {response.json().get('message')}")
        raise SystemExit("refused fields: " + "; ".join(refused or [str(error)]))


def search(yql, profile, **extra):
    response = requests.post(f"{VESPA}/search/", json={
        "yql": yql, "ranking": profile, "query": "جستجو", "language": "fa",
        "input.query(q_embedding)": VECTOR, **extra,
    }, timeout=60)
    root = response.json().get("root", {})
    if not response.ok or root.get("errors"):
        raise SystemExit(f"{profile}: HTTP {response.status_code}: {response.text[:3000]}")
    return root.get("children", [])


def main():
    page = ("https://example.test/a", "example.test", "آزمایش جستجو", "توضیح", None,
            None, 1, 50, 0, None, 0.0, 0.0, 50.0, 0.0, 0.0, 1, False, "unchecked",
            None, None, 0, "", 1, 1)
    feed_checked(stable_id("page", page[0]), page_document(page, "متن آزمایش", VECTOR, 0.5))
    ranking = (0, 50, 0, 50, 0, 0, 0, 1, False, "unchecked", None, None, 0)
    feed_checked(stable_id("media", "m"), media_document(
        "image", "https://example.test/i.jpg", page[0], page[1], "آزمایش", "", "", 10, 10, "",
        VECTOR, ranking))
    time.sleep(2)

    text_only = 'select * from paida where doc_type contains "page" AND userInput(@query)'
    hybrid = ('select * from paida where doc_type contains "page" AND (userInput(@query) OR '
              '({targetHits: 10}nearestNeighbor(embedding,q_embedding)))')
    for profile in PROFILES:
        hits = search(text_only, profile)
        if not hits or hits[0].get("relevance", 0) <= 0:
            raise SystemExit(f"{profile}: lexical query found nothing or scored zero: {hits}")
        if not search(hybrid, profile):
            raise SystemExit(f"{profile}: hybrid query found nothing")
    site = ('select * from paida where doc_type contains "page" AND '
            '(site_host contains @site OR site_host matches @site_regex) AND userInput(@query)')
    if not search(site, "hybrid", site="example.test", site_regex=r".*\\.example\\.test$"):
        raise SystemExit("site: filter query found nothing")
    print(f"Vespa smoke passed for {len(PROFILES)} rank profiles")


if __name__ == "__main__":
    main()
