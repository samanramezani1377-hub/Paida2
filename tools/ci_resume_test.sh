#!/usr/bin/env bash
# Run the real index build on synthetic rows, interrupt it, move the checkpoint to a
# brand new Vespa container and finish it there, as two manual runs would.
set -euo pipefail
admin_url="$PAIDA_DATABASE_URL"
psql "$admin_url" -v ON_ERROR_STOP=1 -q -f migrations/0003_judge_snapshot.sql
python3 tools/pipeline_seed.py
# Twice: a restored database checkpoint already holds the reader role.
python3 tools/create_search_index_reader.py >/dev/null
password=$(python3 tools/create_search_index_reader.py)
export PAIDA_DATABASE_URL="postgresql://paida_search_index_reader:$password@127.0.0.1:5432/paida2_ci"
python3 tools/verify_search_index_reader.py
python3 tools/build_host_pagerank.py --database-url "$PAIDA_DATABASE_URL" \
  --output "$RUNNER_TEMP/pagerank.json" --work-db "$RUNNER_TEMP/pagerank.sqlite"

build() {
  PAIDA_INDEX_BATCH_SIZE=32 python3 tools/build_main_search_index.py \
    --database-url "$PAIDA_DATABASE_URL" --state-file "$RUNNER_TEMP/index-state.json" \
    --pagerank-file "$RUNNER_TEMP/pagerank.json" --output "$RUNNER_TEMP/index-manifest.json" \
    --embedding-cache "$RUNNER_TEMP/vectors.sqlite"
}
wait_for() {
  for _ in $(seq 1 90); do
    curl -fsS --max-time 5 "$1" >/dev/null 2>&1 && return 0
    sleep 5
  done
  echo "Timed out waiting for $1" >&2
  return 1
}

status=0
PAIDA_STOP_AFTER_BATCHES=2 build || status=$?
[[ "$status" == 130 ]] || { echo "expected an interrupted build, got exit $status"; exit 1; }

docker stop --time 180 vespa >/dev/null
docker inspect --format 'Vespa stop: exit={{.State.ExitCode}}' vespa
bash tools/index_checkpoint.sh pack
docker rm vespa >/dev/null
sudo rm -rf "$RUNNER_TEMP/paida2-main-index" "$RUNNER_TEMP/index-state.json"
bash tools/index_checkpoint.sh unpack
var="$RUNNER_TEMP/paida2-main-index/vespa-var"
sudo chown -R 1000:1000 "$var"
docker run -d --name vespa --hostname vespa --privileged --ulimit nofile=65535:65535 \
  -v "$var:/opt/vespa/var" -p 8080:8080 -p 19071:19071 vespaengine/vespa:8.763.13 >/dev/null
wait_for http://127.0.0.1:19071/state/v1/health
curl -fsS -H "Content-Type: application/zip" --data-binary @"$RUNNER_TEMP/app.zip" \
  http://127.0.0.1:19071/application/v2/tenant/default/prepareandactivate >/dev/null
wait_for http://127.0.0.1:8080/state/v1/health
sleep 20

build
# The resume test uses a clean index: 150 seeded rows of each document kind.
# Query smoke documents are fed separately after this exact-count validation.
python3 - <<'PY'
import requests
expected = {"page": 150, "image": 150, "video": 150}
for kind, count in expected.items():
    root = requests.post("http://127.0.0.1:8080/search/", json={
        "yql": "select url from paida where " + (
            'doc_type contains "page"' if kind == "page" else f'media_type contains "{kind}"'), "hits": 0}, timeout=60).json()["root"]
    found = root["fields"]["totalCount"]
    print(f"{kind}: {found} documents after resume")
    if found != count:
        raise SystemExit(f"resume lost or duplicated documents: {kind} expected {count}, found {found}")
PY

# The backfill must derive the same keys as the builder from the finished index.
python3 tools/backfill_embedding_cache.py --database-url "$PAIDA_DATABASE_URL" \
  --state-file "$RUNNER_TEMP/index-state.json" --cache "$RUNNER_TEMP/backfill.sqlite"
python3 - <<'PY'
import os, sqlite3
def keys(name):
    db = sqlite3.connect(os.path.join(os.environ["RUNNER_TEMP"], name))
    return {row[0] for row in db.execute("SELECT input_hash FROM embedding_cache")}
built, filled = keys("vectors.sqlite"), keys("backfill.sqlite")
if not filled or filled != built:
    raise SystemExit(f"backfill keys differ from builder keys: {len(filled)} vs {len(built)}")
print(f"Embedding cache backfill matched {len(filled)} builder keys")
PY

# Run the Judge retrieval step against the same restored index.
printf '# category: ci\nمتن ساختگی\nصفحه آزمایشی\n' > "$RUNNER_TEMP/queries.tsv"
python3 - <<'PY'
import json, os, sys
sys.path.insert(0, "tools")
from judge_search import VESPA_VARIANTS
with open(os.path.join(os.environ["RUNNER_TEMP"], "judge-manifest.json"), "w") as out:
    json.dump({"judge_schema_version": 2, "ranking_profiles": list(VESPA_VARIANTS),
               "page_documents_fed": 150}, out)
PY
python3 tools/judge_search.py --database-url "$PAIDA_DATABASE_URL" \
  --index-manifest "$RUNNER_TEMP/judge-manifest.json" --queries "$RUNNER_TEMP/queries.tsv" \
  --output "$RUNNER_TEMP/report/results.json" --snapshot-output "$RUNNER_TEMP/report/snapshot.json" \
  --checkpoint "$RUNNER_TEMP/report/retrieval.json" --excerpt-cache "$RUNNER_TEMP/report/excerpts-cache.json"
python3 - <<'PY'
import json, os
rows = json.load(open(os.path.join(os.environ["RUNNER_TEMP"], "report", "results.json")))
empty = [(r["query"], v) for r in rows for v, d in r["variants"].items() if not d["hits"]]
if empty:
    raise SystemExit(f"Judge retrieval returned nothing for: {empty}")
print(f"Judge retrieval passed for {len(rows)} queries")
PY

# Run the evaluator on those results. A pre-filled score cache stands in for the
# multi-gigabyte model, so this checks pairing, metrics and report writing.
repo="$PWD"
(
  cd "$RUNNER_TEMP"
  PYTHONPATH="$repo/tools" python3 - <<'PY'
import json
from pathlib import Path
import judge
rows = json.loads(Path("report/results.json").read_text(encoding="utf-8"))
excerpts = json.loads(Path("report/excerpts.json").read_text(encoding="utf-8"))
cache = {}
for row in rows:
    for variant in judge.VARIANTS:
        for hit in row["variants"][variant]["hits"]:
            hit["excerpt"] = excerpts.get(hit["url"], "")
            for passage in judge.passages(hit):
                cache[judge.key(row["query"], passage)] = 0.6
Path("judged").mkdir(exist_ok=True)
Path("judged/scores.json").write_text(json.dumps(cache), encoding="utf-8")
PY
  python3 "$repo/tools/judge.py" >/dev/null
  test -s judged/summary.md && test -s judged/metrics.json
)
echo "Judge evaluation passed"
