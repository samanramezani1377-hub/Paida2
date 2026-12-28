#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
kind, path = sys.argv[1], Path(sys.argv[2])
if kind == "complete":
    from verify_main_search_bundle import validate_bundle
    validate_bundle(path)
scope = "complete_index" if kind == "complete" else "partial_index_checkpoint"
manifest = json.loads((path / "index-manifest.json").read_text(encoding="utf-8"))
required = {"bm25_only","bm25_pagerank","hybrid_no_pagerank","hybrid_full_no_pagerank","hybrid_full_no_spam","hybrid_full_no_quality","hybrid_full_no_trust","hybrid_full_no_authority","hybrid_full"}
missing = sorted(required - set(manifest.get("ranking_profiles", [])))
if manifest.get("judge_schema_version") != 2 or missing:
    raise SystemExit("Judge schema v2 profiles missing: " + ", ".join(missing))
sid = (path / "snapshot-id.txt").read_text().strip()
with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
    out.write(f"id={sid}\npath={path}\nevaluation_scope={scope}\n")
print(f"Verified {scope}: snapshot={sid}")
