#!/usr/bin/env python3
"""Assert the index-builder connection is genuinely read-only."""
import os
import psycopg

url = os.environ["PAIDA_DATABASE_URL"]
with psycopg.connect(url) as conn:
    setting = conn.execute("SHOW default_transaction_read_only").fetchone()[0]
    if setting.lower() != "on":
        raise SystemExit(f"reader role is not read-only by default: {setting}")
    if conn.execute(
        "SELECT has_table_privilege(current_user, 'judge_snapshot.pages', 'SELECT')"
    ).fetchone()[0] is not True:
        raise SystemExit("judge reader cannot SELECT the snapshot pages")
    if conn.execute(
        "SELECT has_table_privilege(current_user, 'judge_snapshot.pages', 'UPDATE')"
    ).fetchone()[0] is not False:
        raise SystemExit("judge reader unexpectedly has UPDATE privilege")
    try:
        conn.execute("UPDATE judge_snapshot.pages SET title=title WHERE FALSE")
    except psycopg.errors.ReadOnlySqlTransaction:
        conn.rollback()
    else:
        raise SystemExit("read-only transaction accepted an UPDATE statement")
    conn.rollback()
print("Search-index source access is SELECT-only and default_transaction_read_only=on.")
