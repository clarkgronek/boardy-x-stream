#!/usr/bin/env python3
"""Bulk-load scraped following rows (NDJSON) into growth.x_following.

Reads the NDJSON produced by ingest_following.py and upserts it into the
Supabase table growth.x_following using a fast COPY-into-staging + INSERT/SELECT
pattern. Idempotent per source_user_id (delete-then-insert), so it does NOT
require adding a unique constraint to the production table.

Why a direct connection (not the Supabase MCP)?
  Each row's `following` JSONB is ~0.5 MB; 20k rows is multiple GB. That must
  go over a real Postgres connection, not through MCP tool-call arguments.

Setup:
    pip install psycopg2-binary
    # add to .env (Supabase -> Project Settings -> Database -> Connection string):
    #   SUPABASE_DB_URL=postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres

Usage:
    python3 scripts/load_following_supabase.py stream/x_following_rows.ndjson
    python3 scripts/load_following_supabase.py stream/x_following_rows.ndjson --batch 500 --dry-run
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stream_lib import load_env  # noqa: E402

TARGET_SCHEMA = "growth"
TARGET_TABLE = "x_following"


def get_conn(dsn: str):
    try:
        import psycopg2
    except ImportError:
        sys.exit(
            "psycopg2 not installed. Run: pip install psycopg2-binary"
        )
    return psycopg2.connect(dsn)


def iter_batches(path: Path, batch: int):
    rows: list[str] = []
    for line in path.open("r", encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rows.append(line)
        if len(rows) >= batch:
            yield rows
            rows = []
    if rows:
        yield rows


def load_batch(cur, rows: list[str]) -> int:
    cur.execute("create temporary table _stage (data jsonb) on commit drop;")
    buf = io.StringIO()
    for line in rows:
        # COPY text format: escape backslashes and tabs; jsonb on one line.
        safe = line.replace("\\", "\\\\").replace("\t", "\\t")
        buf.write(safe + "\n")
    buf.seek(0)
    cur.copy_expert("copy _stage (data) from stdin", buf)

    cur.execute(
        f"""
        delete from {TARGET_SCHEMA}.{TARGET_TABLE} t
        using _stage s
        where t.source_user_id = s.data->>'source_user_id';
        """
    )
    cur.execute(
        f"""
        insert into {TARGET_SCHEMA}.{TARGET_TABLE}
            (source_user_id, source_username, source_name, following_count,
             following_ids, following_usernames, following)
        select
            s.data->>'source_user_id',
            s.data->>'source_username',
            s.data->>'source_name',
            (s.data->>'following_count')::int,
            s.data->'following_ids',
            s.data->'following_usernames',
            s.data->'following'
        from _stage s;
        """
    )
    cur.execute("drop table if exists _stage;")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="Upsert NDJSON following rows into growth.x_following.")
    ap.add_argument("ndjson", help="Path to NDJSON rows from ingest_following.py")
    ap.add_argument("--batch", type=int, default=200, help="Rows per transaction")
    ap.add_argument("--dry-run", action="store_true", help="Parse + validate only, no DB writes")
    args = ap.parse_args()

    load_env()
    path = Path(args.ndjson)
    if not path.exists():
        sys.exit(f"file not found: {path}")

    if args.dry_run:
        n = 0
        for line in path.open("r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            assert "source_user_id" in rec and "following" in rec, "bad row shape"
            n += 1
        print(f"[dry-run] {n} valid rows in {path}")
        return 0

    dsn = os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        sys.exit("SUPABASE_DB_URL not set in .env (Supabase connection string required).")

    conn = get_conn(dsn)
    total = 0
    try:
        for rows in iter_batches(path, args.batch):
            with conn:
                with conn.cursor() as cur:
                    total += load_batch(cur, rows)
            print(f"[load] upserted {total} rows so far", flush=True)
    finally:
        conn.close()
    print(f"[complete] upserted {total} rows into {TARGET_SCHEMA}.{TARGET_TABLE}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
