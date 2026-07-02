#!/usr/bin/env python3
"""Load mentions NDJSON into growth.x_user_mentions, growth.x_user_replies
and growth.x_user_retweets.

Accepts either NDJSON shape:
  * grouped rows from ingest_mentions.py (one row per user, `mentions` array)
  * flat rows from get_mentions.py (one row per tweet, `mentioned_user_id`)

x_user_mentions gets the full mentions timeline (every tweet, all types).
The other two tables are split views, classified via referenced_tweets:
  * replied_to                 -> x_user_replies  (mention_type=reply)
  * no reference (organic @)   -> x_user_replies  (mention_type=mention)
  * retweeted                  -> x_user_retweets (mention_type=retweet)
  * quoted (and not a reply)   -> x_user_retweets (mention_type=quote)

Uses the COPY-into-staging + delete/insert pattern from
load_following_supabase.py. Idempotent per source_user_id.

Usage:
    python3 scripts/load_mentions_supabase.py stream/x_mentions_rows.ndjson
    python3 scripts/load_mentions_supabase.py stream/x_mentions_rows.ndjson --batch 500 --dry-run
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

TABLE_SPECS = {
    "x_user_mentions": ("mention_count", "mention_ids", "mentioner_usernames", "mentions"),
    "x_user_replies": ("reply_count", "reply_ids", "replier_usernames", "replies"),
    "x_user_retweets": ("retweet_count", "retweet_ids", "retweeter_usernames", "retweets"),
}


def classify(tweet: dict) -> str:
    types = {r.get("type") for r in tweet.get("referenced_tweets") or []}
    if "retweeted" in types:
        return "retweet"
    if "replied_to" in types:
        return "reply"
    if "quoted" in types:
        return "quote"
    return "mention"


def flatten_tweet(tweet: dict) -> dict:
    author = tweet.get("author") or {}
    author_pm = author.get("public_metrics") or {}
    pm = tweet.get("public_metrics") or {}
    refs = tweet.get("referenced_tweets") or []
    return {
        "id": tweet.get("id"),
        "text": tweet.get("text"),
        "lang": tweet.get("lang"),
        "created_at": tweet.get("created_at"),
        "conversation_id": tweet.get("conversation_id"),
        "mention_type": classify(tweet),
        "referenced_tweet_ids": {r.get("type"): r.get("id") for r in refs} or None,
        "author_id": tweet.get("author_id"),
        "author_username": author.get("username"),
        "author_name": author.get("name"),
        "author_followers_count": author_pm.get("followers_count"),
        "author_verified": author.get("verified"),
        "like_count": pm.get("like_count"),
        "reply_count": pm.get("reply_count"),
        "retweet_count": pm.get("retweet_count"),
        "quote_count": pm.get("quote_count"),
        "impression_count": pm.get("impression_count"),
    }


def iter_user_rows(path: Path):
    """Yield (source_user_id, source_username, source_name, [flat tweets]) per user.

    Grouped rows (ingest_mentions.py) yield directly; flat rows (get_mentions.py)
    are accumulated per user and yielded at EOF.
    """
    flat_by_user: dict[str, dict] = {}
    for line in path.open("r", encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if "mentions" in rec:  # grouped shape
            yield (
                rec["mentioned_user_id"],
                rec.get("mentioned_user"),
                rec.get("mentioned_name"),
                [flatten_tweet(t) for t in rec["mentions"]],
            )
        else:  # flat shape
            uid = rec.get("mentioned_user_id")
            if not uid:
                raise ValueError("row missing mentioned_user_id")
            entry = flat_by_user.setdefault(
                uid, {"username": rec.get("mentioned_user"), "tweets": []}
            )
            entry["tweets"].append(flatten_tweet(rec))
    for uid, entry in flat_by_user.items():
        yield uid, entry["username"], None, entry["tweets"]


def build_table_rows(uid: str, username: str | None, name: str | None,
                     tweets: list[dict]) -> dict[str, dict]:
    """Return one staging row per target table for this user."""
    replies = [t for t in tweets if t["mention_type"] in ("reply", "mention")]
    retweets = [t for t in tweets if t["mention_type"] in ("retweet", "quote")]
    out: dict[str, dict] = {}
    for table, subset in (
        ("x_user_mentions", tweets),
        ("x_user_replies", replies),
        ("x_user_retweets", retweets),
    ):
        count_col, ids_col, users_col, list_col = TABLE_SPECS[table]
        out[table] = {
            "source_user_id": uid,
            "source_username": username,
            "source_name": name,
            count_col: len(subset),
            ids_col: [t["id"] for t in subset],
            users_col: sorted({t["author_username"] for t in subset if t["author_username"]}),
            list_col: subset,
        }
    return out


def load_batch(cur, table: str, rows: list[dict]) -> None:
    count_col, ids_col, users_col, list_col = TABLE_SPECS[table]
    cur.execute("create temporary table _stage (data jsonb) on commit drop;")
    buf = io.StringIO()
    for row in rows:
        line = json.dumps(row, ensure_ascii=False)
        safe = line.replace("\\", "\\\\").replace("\t", "\\t")
        buf.write(safe + "\n")
    buf.seek(0)
    cur.copy_expert("copy _stage (data) from stdin", buf)
    cur.execute(
        f"""
        delete from {TARGET_SCHEMA}.{table} t
        using _stage s
        where t.source_user_id = s.data->>'source_user_id';
        """
    )
    cur.execute(
        f"""
        insert into {TARGET_SCHEMA}.{table}
            (source_user_id, source_username, source_name,
             {count_col}, {ids_col}, {users_col}, {list_col})
        select
            s.data->>'source_user_id',
            s.data->>'source_username',
            s.data->>'source_name',
            (s.data->>'{count_col}')::int,
            s.data->'{ids_col}',
            s.data->'{users_col}',
            s.data->'{list_col}'
        from _stage s;
        """
    )
    cur.execute("drop table if exists _stage;")


def main() -> int:
    ap = argparse.ArgumentParser(description="Load mentions NDJSON into the three mention tables.")
    ap.add_argument("ndjson", help="Path to NDJSON from ingest_mentions.py or get_mentions.py")
    ap.add_argument("--batch", type=int, default=200, help="Users per transaction")
    ap.add_argument("--dry-run", action="store_true", help="Parse + classify only, no DB writes")
    args = ap.parse_args()

    load_env()
    path = Path(args.ndjson)
    if not path.exists():
        sys.exit(f"file not found: {path}")

    if args.dry_run:
        users = tweets = 0
        for _uid, _u, _n, ts in iter_user_rows(path):
            users += 1
            tweets += len(ts)
        print(f"[dry-run] {users} users, {tweets} mentions in {path}")
        return 0

    dsn = os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        sys.exit("SUPABASE_DB_URL not set in .env")
    import psycopg2

    conn = psycopg2.connect(dsn)
    total_users = 0
    total_tweets = 0
    pending: dict[str, list[dict]] = {t: [] for t in TABLE_SPECS}

    def flush():
        with conn:
            with conn.cursor() as cur:
                for table, rows in pending.items():
                    if rows:
                        load_batch(cur, table, rows)
        for rows in pending.values():
            rows.clear()

    try:
        for uid, username, name, tweets in iter_user_rows(path):
            for table, row in build_table_rows(uid, username, name, tweets).items():
                pending[table].append(row)
            total_users += 1
            total_tweets += len(tweets)
            if len(pending["x_user_mentions"]) >= args.batch:
                flush()
                print(f"[load] {total_users} users ({total_tweets} mentions) so far", flush=True)
        flush()
    finally:
        conn.close()
    print(
        f"[complete] upserted {total_users} users / {total_tweets} mentions into "
        f"{', '.join(TARGET_SCHEMA + '.' + t for t in TABLE_SPECS)}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
