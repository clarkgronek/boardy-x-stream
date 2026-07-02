#!/usr/bin/env python3
"""Compute per-user top-10 reply/retweet targets and load into Supabase.

Target tables (one row per source user):
  - growth.x_user_replies
  - growth.x_user_retweets

For each source user from stream/usernames/on-stream.txt:
  - fetch recent timeline (/2/users/{id}/tweets, max 100)
  - count reply targets (replied_to)
  - count retweet targets (retweeted)
  - store top-10 targets as JSON in replies / retweets columns

Writes are idempotent by source_user_id (delete-then-insert).
Progress is resumable via checkpoint.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
INPUT_FILE = ROOT / "stream" / "usernames" / "on-stream.txt"
REPORT_DIR = ROOT / "stream" / "reports"
CHECKPOINT_FILE = REPORT_DIR / "top10_interactions_supabase_checkpoint.json"

LOOKUP_BY_USERNAMES_URL = "https://api.x.com/2/users/by"
LOOKUP_BY_IDS_URL = "https://api.x.com/2/users"
USER_POSTS_URL = "https://api.x.com/2/users/{id}/tweets"

TARGET_SCHEMA = "growth"
REPLIES_TABLE = "x_user_replies"
RETWEETS_TABLE = "x_user_retweets"

LOOKUP_BATCH = 100
SAVE_EVERY = 200
TOP_N = 10
REQUEST_TIMEOUT = 40
MAX_RETRIES = 6


def load_env() -> dict[str, str]:
    env_path = ROOT / ".env"
    values: dict[str, str] = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    for k, v in os.environ.items():
        values[k] = v
    return values


def bearer(env: dict[str, str]) -> str:
    token = env.get("X_BEARER_TOKEN") or env.get("X_API_BEARER_TOKEN")
    if not token:
        raise RuntimeError("Missing X_BEARER_TOKEN in environment/.env")
    return token


def get_conn(dsn: str):
    try:
        import psycopg2
    except ImportError:
        sys.exit("psycopg2 not installed. Run: pip install psycopg2-binary")
    return psycopg2.connect(dsn)


def request_json(
    method: str,
    url: str,
    token: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            url,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "x-enterprise-top10-loader/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""

            if exc.code == 429:
                reset = exc.headers.get("x-rate-limit-reset")
                wait = 10
                if reset and reset.isdigit():
                    wait = max(1, int(reset) - int(time.time()) + 1)
                print(f"[rate-limit] 429 on {url}; sleeping {wait}s", flush=True)
                time.sleep(wait)
                continue

            if exc.code in (500, 502, 503, 504):
                wait = min(2**attempt, 30)
                print(
                    f"[retry] {exc.code} on {url}; attempt {attempt}/{MAX_RETRIES}, sleep {wait}s",
                    flush=True,
                )
                time.sleep(wait)
                continue

            if exc.code in (401, 403, 404):
                return {"errors": [{"status": exc.code, "detail": body[:500]}]}

            raise RuntimeError(f"HTTP {exc.code} for {url}: {body[:500]}") from exc
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            wait = min(2**attempt, 30)
            print(
                f"[retry] transport error on {url}; attempt {attempt}/{MAX_RETRIES}, sleep {wait}s: {exc}",
                flush=True,
            )
            time.sleep(wait)
    raise RuntimeError(f"Failed request after retries: {url}") from last_error


def chunked(seq: list[str], n: int) -> list[list[str]]:
    return [seq[i : i + n] for i in range(0, len(seq), n)]


def parse_usernames(path: Path) -> list[str]:
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("@"):
            s = s[1:]
        out.append(s)
    return out


def save_checkpoint(
    idx: int,
    usernames: list[str],
    username_to_id: dict[str, str],
    id_to_username: dict[str, str],
    stats: dict[str, int],
) -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "idx": idx,
        "total_usernames": len(usernames),
        "username_to_id": username_to_id,
        "id_to_username": id_to_username,
        "stats": stats,
        "updated_at": int(time.time()),
    }
    CHECKPOINT_FILE.write_text(json.dumps(payload), encoding="utf-8")


def load_checkpoint() -> dict[str, Any] | None:
    if not CHECKPOINT_FILE.exists():
        return None
    try:
        return json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def resolve_user_ids(
    token: str, usernames: list[str], cached: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    username_to_id = {str(k).lower(): str(v) for k, v in cached.items()}
    id_to_username: dict[str, str] = {}

    pending = [u for u in usernames if u.lower() not in username_to_id]
    if pending:
        print(f"[lookup] resolving {len(pending)} usernames to ids...", flush=True)
    for i, group in enumerate(chunked(pending, LOOKUP_BATCH), start=1):
        payload = request_json(
            "GET",
            LOOKUP_BY_USERNAMES_URL,
            token,
            params={"usernames": ",".join(group), "user.fields": "username,name"},
        )
        for u in payload.get("data", []) or []:
            uid = str(u.get("id", ""))
            uname = str(u.get("username", ""))
            if uid and uname:
                username_to_id[uname.lower()] = uid
                id_to_username[uid] = uname
        if i % 50 == 0:
            total_batches = (len(pending) + LOOKUP_BATCH - 1) // LOOKUP_BATCH
            print(f"[lookup] batch {i}/{total_batches}", flush=True)

    for uid in username_to_id.values():
        id_to_username.setdefault(uid, id_to_username.get(uid, ""))
    return username_to_id, id_to_username


def enrich_unknown_ids(token: str, ids: list[str], id_to_username: dict[str, str]) -> None:
    unknown = [x for x in ids if x not in id_to_username]
    if not unknown:
        return
    for group in chunked(unknown, LOOKUP_BATCH):
        payload = request_json(
            "GET",
            LOOKUP_BY_IDS_URL,
            token,
            params={"ids": ",".join(group), "user.fields": "username"},
        )
        for u in payload.get("data", []) or []:
            uid = str(u.get("id", ""))
            uname = str(u.get("username", ""))
            if uid and uname:
                id_to_username[uid] = uname


def load_batch(cur, reply_rows: list[dict[str, Any]], retweet_rows: list[dict[str, Any]]) -> int:
    if not reply_rows and not retweet_rows:
        return 0

    # Replies batch
    if reply_rows:
        cur.execute("create temporary table _stage_replies (data jsonb) on commit drop;")
        buf = io.StringIO()
        for row in reply_rows:
            line = json.dumps(row)
            safe = line.replace("\\", "\\\\").replace("\t", "\\t")
            buf.write(safe + "\n")
        buf.seek(0)
        cur.copy_expert("copy _stage_replies (data) from stdin", buf)
        cur.execute(
            f"""
            delete from {TARGET_SCHEMA}.{REPLIES_TABLE} t
            using _stage_replies s
            where t.source_user_id = s.data->>'source_user_id';
            """
        )
        cur.execute(
            f"""
            insert into {TARGET_SCHEMA}.{REPLIES_TABLE}
                (source_user_id, source_username, source_name, reply_count,
                 reply_ids, replier_usernames, replies, scraped_at)
            select
                s.data->>'source_user_id',
                s.data->>'source_username',
                s.data->>'source_name',
                coalesce((s.data->>'reply_count')::int, 0),
                s.data->'reply_ids',
                s.data->'replier_usernames',
                s.data->'replies',
                coalesce((s.data->>'scraped_at')::timestamptz, now())
            from _stage_replies s;
            """
        )
        cur.execute("drop table if exists _stage_replies;")

    # Retweets batch
    if retweet_rows:
        cur.execute("create temporary table _stage_retweets (data jsonb) on commit drop;")
        buf = io.StringIO()
        for row in retweet_rows:
            line = json.dumps(row)
            safe = line.replace("\\", "\\\\").replace("\t", "\\t")
            buf.write(safe + "\n")
        buf.seek(0)
        cur.copy_expert("copy _stage_retweets (data) from stdin", buf)
        cur.execute(
            f"""
            delete from {TARGET_SCHEMA}.{RETWEETS_TABLE} t
            using _stage_retweets s
            where t.source_user_id = s.data->>'source_user_id';
            """
        )
        cur.execute(
            f"""
            insert into {TARGET_SCHEMA}.{RETWEETS_TABLE}
                (source_user_id, source_username, source_name, retweet_count,
                 retweet_ids, retweeter_usernames, retweets, scraped_at)
            select
                s.data->>'source_user_id',
                s.data->>'source_username',
                s.data->>'source_name',
                coalesce((s.data->>'retweet_count')::int, 0),
                s.data->'retweet_ids',
                s.data->'retweeter_usernames',
                s.data->'retweets',
                coalesce((s.data->>'scraped_at')::timestamptz, now())
            from _stage_retweets s;
            """
        )
        cur.execute("drop table if exists _stage_retweets;")

    return max(len(reply_rows), len(retweet_rows))


def top_targets(counter: Counter[str], id_to_username: dict[str, str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for target_id, count in counter.most_common(TOP_N):
        rows.append(
            {
                "target_user_id": target_id,
                "target_username": id_to_username.get(target_id, f"id:{target_id}"),
                "count": int(count),
            }
        )
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Load per-user top-10 reply/retweet targets into growth.x_user_replies / growth.x_user_retweets."
    )
    ap.add_argument("--limit", type=int, default=0, help="Process only first N source users (0 = all)")
    ap.add_argument("--resume", action="store_true", help="Resume from checkpoint if present")
    ap.add_argument("--dry-run", action="store_true", help="Compute only, no DB writes")
    args = ap.parse_args()

    if not INPUT_FILE.exists():
        raise RuntimeError(f"Input file not found: {INPUT_FILE}")

    env = load_env()
    token = bearer(env)
    usernames = parse_usernames(INPUT_FILE)
    if args.limit > 0:
        usernames = usernames[: args.limit]
    print(f"[start] usernames: {len(usernames)} from {INPUT_FILE}", flush=True)

    cp = load_checkpoint() if args.resume else None
    if cp and cp.get("total_usernames") == len(usernames):
        idx = int(cp.get("idx", 0))
        username_to_id = {str(k): str(v) for k, v in (cp.get("username_to_id") or {}).items()}
        id_to_username = {str(k): str(v) for k, v in (cp.get("id_to_username") or {}).items()}
        stats = {str(k): int(v) for k, v in (cp.get("stats") or {}).items()}
        print(f"[resume] checkpoint loaded at index {idx}", flush=True)
    else:
        idx = 0
        username_to_id = {}
        id_to_username = {}
        stats = {
            "users_with_id": 0,
            "users_processed": 0,
            "users_no_posts": 0,
            "users_failed": 0,
            "tweets_scanned": 0,
            "reply_events": 0,
            "retweet_events": 0,
            "rows_written": 0,
        }

    username_to_id, resolved = resolve_user_ids(token, usernames, username_to_id)
    id_to_username.update(resolved)
    stats["users_with_id"] = len(username_to_id)
    print(f"[lookup] resolved ids: {len(username_to_id)} / {len(usernames)}", flush=True)

    user_list = [u for u in usernames if u.lower() in username_to_id]
    total = len(user_list)

    conn = None
    if not args.dry_run:
        dsn = env.get("SUPABASE_DB_URL")
        if not dsn:
            raise RuntimeError("SUPABASE_DB_URL not set in .env")
        conn = get_conn(dsn)

    try:
        for pos in range(idx, total):
            source_username = user_list[pos]
            source_user_id = username_to_id[source_username.lower()]
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            params = {
                "max_results": 100,
                "tweet.fields": "referenced_tweets,in_reply_to_user_id",
                "expansions": "referenced_tweets.id,referenced_tweets.id.author_id,in_reply_to_user_id",
                "user.fields": "username",
            }
            payload = request_json("GET", USER_POSTS_URL.format(id=source_user_id), token, params=params)
            errors = payload.get("errors") or []
            if errors and not payload.get("data"):
                stats["users_failed"] += 1
                stats["users_processed"] += 1
                reply_row = {
                    "source_user_id": source_user_id,
                    "source_username": source_username,
                    "source_name": source_username,
                    "reply_count": 0,
                    "reply_ids": [],
                    "replier_usernames": [],
                    "replies": [],
                    "scraped_at": now_iso,
                }
                retweet_row = {
                    "source_user_id": source_user_id,
                    "source_username": source_username,
                    "source_name": source_username,
                    "retweet_count": 0,
                    "retweet_ids": [],
                    "retweeter_usernames": [],
                    "retweets": [],
                    "scraped_at": now_iso,
                }
                if not args.dry_run and conn is not None:
                    with conn:
                        with conn.cursor() as cur:
                            load_batch(cur, [reply_row], [retweet_row])
                    stats["rows_written"] += 1
                if (pos + 1) % SAVE_EVERY == 0:
                    save_checkpoint(pos + 1, usernames, username_to_id, id_to_username, stats)
                    print(f"[progress] {pos + 1}/{total} users (failed={stats['users_failed']})", flush=True)
                continue

            includes = payload.get("includes") or {}
            page_users = includes.get("users") or []
            page_tweets = includes.get("tweets") or []
            page_user_map = {
                str(u.get("id", "")): str(u.get("username", ""))
                for u in page_users
                if u.get("id")
            }
            page_tweet_author = {
                str(t.get("id", "")): str(t.get("author_id", ""))
                for t in page_tweets
                if t.get("id")
            }
            for k, v in page_user_map.items():
                if v:
                    id_to_username[k] = v

            data = payload.get("data") or []
            stats["users_processed"] += 1
            if not data:
                stats["users_no_posts"] += 1
                reply_row = {
                    "source_user_id": source_user_id,
                    "source_username": source_username,
                    "source_name": source_username,
                    "reply_count": 0,
                    "reply_ids": [],
                    "replier_usernames": [],
                    "replies": [],
                    "scraped_at": now_iso,
                }
                retweet_row = {
                    "source_user_id": source_user_id,
                    "source_username": source_username,
                    "source_name": source_username,
                    "retweet_count": 0,
                    "retweet_ids": [],
                    "retweeter_usernames": [],
                    "retweets": [],
                    "scraped_at": now_iso,
                }
                if not args.dry_run and conn is not None:
                    with conn:
                        with conn.cursor() as cur:
                            load_batch(cur, [reply_row], [retweet_row])
                    stats["rows_written"] += 1
                if (pos + 1) % SAVE_EVERY == 0:
                    save_checkpoint(pos + 1, usernames, username_to_id, id_to_username, stats)
                    print(f"[progress] {pos + 1}/{total} users", flush=True)
                continue

            stats["tweets_scanned"] += len(data)

            reply_counter: Counter[str] = Counter()
            retweet_counter: Counter[str] = Counter()
            unknown_target_ids: set[str] = set()

            for t in data:
                refs = t.get("referenced_tweets") or []
                for ref in refs:
                    rtype = ref.get("type")
                    parent_id = str(ref.get("id", ""))
                    if rtype == "replied_to":
                        target_id = str(t.get("in_reply_to_user_id") or "") or page_tweet_author.get(parent_id, "")
                        if target_id and target_id != source_user_id:
                            reply_counter[target_id] += 1
                            stats["reply_events"] += 1
                            if target_id not in id_to_username:
                                unknown_target_ids.add(target_id)
                    elif rtype == "retweeted":
                        target_id = page_tweet_author.get(parent_id, "")
                        if target_id and target_id != source_user_id:
                            retweet_counter[target_id] += 1
                            stats["retweet_events"] += 1
                            if target_id not in id_to_username:
                                unknown_target_ids.add(target_id)

            if unknown_target_ids:
                enrich_unknown_ids(token, sorted(unknown_target_ids), id_to_username)

            reply_top = top_targets(reply_counter, id_to_username)
            retweet_top = top_targets(retweet_counter, id_to_username)

            reply_row = {
                "source_user_id": source_user_id,
                "source_username": source_username,
                "source_name": source_username,
                "reply_count": int(sum(reply_counter.values())),
                "reply_ids": [r["target_user_id"] for r in reply_top],
                "replier_usernames": [r["target_username"] for r in reply_top],
                "replies": reply_top,
                "scraped_at": now_iso,
            }
            retweet_row = {
                "source_user_id": source_user_id,
                "source_username": source_username,
                "source_name": source_username,
                "retweet_count": int(sum(retweet_counter.values())),
                "retweet_ids": [r["target_user_id"] for r in retweet_top],
                "retweeter_usernames": [r["target_username"] for r in retweet_top],
                "retweets": retweet_top,
                "scraped_at": now_iso,
            }

            if not args.dry_run and conn is not None:
                with conn:
                    with conn.cursor() as cur:
                        load_batch(cur, [reply_row], [retweet_row])
                stats["rows_written"] += 1

            if (pos + 1) % SAVE_EVERY == 0:
                save_checkpoint(pos + 1, usernames, username_to_id, id_to_username, stats)
                print(
                    f"[progress] {pos + 1}/{total} users | written={stats['rows_written']} "
                    f"tweets={stats['tweets_scanned']} replies={stats['reply_events']} retweets={stats['retweet_events']}",
                    flush=True,
                )

    finally:
        if conn is not None:
            conn.close()

    save_checkpoint(total, usernames, username_to_id, id_to_username, stats)
    print(
        f"[done] processed={stats['users_processed']} written={stats['rows_written']} "
        f"failed={stats['users_failed']} no_posts={stats['users_no_posts']}",
        flush=True,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[stop] interrupted", flush=True)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", flush=True)
        sys.exit(1)
