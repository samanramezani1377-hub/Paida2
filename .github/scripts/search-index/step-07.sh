#!/usr/bin/env bash
set -euo pipefail
docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -v ON_ERROR_STOP=1 \
  -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='paida_snapshot_reader') THEN CREATE ROLE paida_snapshot_reader NOLOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE; END IF; END \$\$; GRANT USAGE ON SCHEMA judge_snapshot TO paida_snapshot_reader; GRANT SELECT ON ALL TABLES IN SCHEMA judge_snapshot TO paida_snapshot_reader; ALTER ROLE paida_snapshot_reader SET default_transaction_read_only=on;"
snapshot_id=$(docker run --rm --network host -e PGPASSWORD="$PGPASSWORD" postgres:19 \
  psql -h 127.0.0.1 -U paida -d paida2_search_index -At -v ON_ERROR_STOP=1 \
  -c "SELECT snapshot_id FROM judge_snapshot.snapshot_imports WHERE import_status='complete' ORDER BY completed_at DESC LIMIT 1")
[[ -n "$snapshot_id" ]] || { echo "No completed snapshot found in PostgreSQL." >&2; exit 1; }
mkdir -p "$RUNNER_TEMP/snapshot"
source_snapshot_id=$(cat "$RUNNER_TEMP/snapshot/snapshot-id.txt")
[[ "$source_snapshot_id" == "$snapshot_id" ]] || {
  echo "::error::Imported dump snapshot ID ($source_snapshot_id) differs from restored database snapshot ID ($snapshot_id)."
  exit 1
}
printf '%s\n' "$snapshot_id" > "$RUNNER_TEMP/snapshot/snapshot-id.txt"
echo "id=$snapshot_id" >> "$GITHUB_OUTPUT"
password=$(python3 tools/create_search_index_reader.py)
echo "::add-mask::$password"
echo "PAIDA_DATABASE_URL=postgresql://paida_search_index_reader:$password@127.0.0.1:5432/paida2_search_index" >> "$GITHUB_ENV"
PAIDA_DATABASE_URL="postgresql://paida_search_index_reader:$password@127.0.0.1:5432/paida2_search_index" python3 tools/verify_search_index_reader.py
