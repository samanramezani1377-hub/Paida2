#!/usr/bin/env python3
"""Create an ephemeral login inheriting the snapshot's SELECT-only role."""
import os
import secrets

import psycopg
from psycopg import sql

admin_url = os.environ["PAIDA_DATABASE_URL"]
password = secrets.token_urlsafe(36)
role = "paida_search_index_reader"
with psycopg.connect(admin_url, autocommit=True) as conn:
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
    # A restored database checkpoint already holds this role and its grants,
    # so it cannot be dropped; rotate the password instead.
    statement = "ALTER ROLE {} " if exists else "CREATE ROLE {} "
    conn.execute(
        sql.SQL(statement + "LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE").format(
            sql.Identifier(role), sql.Literal(password)
        )
    )
    conn.execute(sql.SQL("GRANT paida_snapshot_reader TO {}").format(sql.Identifier(role)))
    conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on")
                 .format(sql.Identifier(role)))
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
        sql.Identifier(conn.info.dbname), sql.Identifier(role)
    ))
print(password)
