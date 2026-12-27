#!/usr/bin/env bash
set -euo pipefail
# Cached/imported snapshots may predate the covering indexes. Create them
# idempotently before the read-only index builder starts.
# Anchor targets are full page URLs and can exceed PostgreSQL's maximum
# B-tree index tuple size. Index a fixed-size digest, then retain the
# exact target predicate in the query to rule out hash collisions.
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -v ON_ERROR_STOP=1 \
  -c "CREATE INDEX IF NOT EXISTS judge_anchor_observations_target_hash_seen_idx ON judge_snapshot.anchor_observations((md5(target)), last_seen DESC)"
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -v ON_ERROR_STOP=1 \
  -c "CREATE INDEX IF NOT EXISTS judge_host_links_target_seen_idx ON judge_snapshot.host_links(target, last_seen DESC)"
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -v ON_ERROR_STOP=1 \
  -c "CREATE INDEX IF NOT EXISTS judge_site_ratings_host_spam_idx ON judge_snapshot.site_ratings(host, spam)"
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -v ON_ERROR_STOP=1 \
  -c "ANALYZE judge_snapshot.anchor_observations; ANALYZE judge_snapshot.host_links; ANALYZE judge_snapshot.site_ratings; ANALYZE judge_snapshot.trusted_hosts;"
