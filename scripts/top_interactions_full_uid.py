#!/usr/bin/env python3
"""Compute top interactions over all resolved user IDs (full coverage).

Uses the resolved username->id map from top_interactions_checkpoint.json, then
processes every unique ID exactly once with concurrent requests.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = ROOT / "stream" / "reports"
SOURCE_CHECKPOINT = REPORT_DIR / "top_interactions_checkpoint.json"
CHECKPOINT_FILE = REPORT_DIR / "top_interactions_uid_checkpoint.json"
OUTPUT_FILE = REPORT_DIR / "top_interactions_onstream_full_uids.json"

LOOKUP_BY_IDS_URL = "https://api.x.com/2/users"
USER_POSTS_URL = "https://api.x.com/2/users/{id}/tweets"

LOOKUP_BATCH = 100
TOP_N = 10
REQUEST_TIMEOUT = 40
MAX_RETRIES = 6
WORKERS = 24
BATCH_SIZE = 400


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
                "User-Agent": "x-enterprise-top-interactions-uids/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            if exc.code == 429:
                reset = exc.headers.get("x-rate-limit-reset")
                wait = 5
                if reset and reset.isdigit():
                    wait = max(1, int(reset) - int(time.time()) + 1)
                time.sleep(wait)
                continue
            if exc.code in (500, 502, 503, 504):
                time.sleep(min(2**attempt, 20))
                continue
            if exc.code in (401, 403, 404):
                return {"errors": [{"status": exc.code, "detail": body[:500]}]}
            raise RuntimeError(f"HTTP {exc.code} for {url}: {body[:500]}") from exc
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(min(2**attempt, 20))
    raise RuntimeError(f"Failed request after retries: {url}") from last_error


def chunked(seq: list[str], n: int) -> list[list[str]]:
    return [seq[i : i + n] for i in range(0, len(seq), n)]


def fetch_user(uid: str, token: str) -> dict[str, Any]:
    params = {
        "max_results": 100,
        "tweet.fields": "referenced_tweets,in_reply_to_user_id",
        "expansions": "referenced_tweets.id,referenced_tweets.id.author_id,in_reply_to_user_id",
        "user.fields": "username",
    }
    payload = request_json("GET", USER_POSTS_URL.format(id=uid), token, params=params)
    errors = payload.get("errors") or []
    if errors and not payload.get("data"):
        return {"failed": 1, "processed": 1}

    includes = payload.get("includes") or {}
    page_users = includes.get("users") or []
    page_tweets = includes.get("tweets") or []
    page_user_map = {str(u.get("id", "")): str(u.get("username", "")) for u in page_users if u.get("id")}
    page_tweet_author = {str(t.get("id", "")): str(t.get("author_id", "")) for t in page_tweets if t.get("id")}

    data = payload.get("data") or []
    if not data:
        return {
            "processed": 1,
            "no_posts": 1,
            "failed": 0,
            "id_to_username_updates": page_user_map,
            "tweets_scanned": 0,
            "reply_counter": {},
            "retweet_counter": {},
            "reply_events": 0,
            "retweet_events": 0,
        }

    reply_counter: Counter[str] = Counter()
    retweet_counter: Counter[str] = Counter()
    reply_events = 0
    retweet_events = 0

    for t in data:
        refs = t.get("referenced_tweets") or []
        for ref in refs:
            rtype = ref.get("type")
            parent_id = str(ref.get("id", ""))
            if rtype == "replied_to":
                target_id = str(t.get("in_reply_to_user_id") or "") or page_tweet_author.get(parent_id, "")
                if target_id and target_id != uid:
                    reply_counter[target_id] += 1
                    reply_events += 1
            elif rtype == "retweeted":
                target_id = page_tweet_author.get(parent_id, "")
                if target_id and target_id != uid:
                    retweet_counter[target_id] += 1
                    retweet_events += 1

    return {
        "processed": 1,
        "no_posts": 0,
        "failed": 0,
        "id_to_username_updates": page_user_map,
        "tweets_scanned": len(data),
        "reply_counter": dict(reply_counter),
        "retweet_counter": dict(retweet_counter),
        "reply_events": reply_events,
        "retweet_events": retweet_events,
    }


def save_checkpoint(
    idx: int,
    uids: list[str],
    id_to_username: dict[str, str],
    reply_counter: Counter[str],
    retweet_counter: Counter[str],
    stats: dict[str, int],
) -> None:
    payload = {
        "idx": idx,
        "total_uids": len(uids),
        "id_to_username": id_to_username,
        "reply_counter": dict(reply_counter),
        "retweet_counter": dict(retweet_counter),
        "stats": stats,
        "updated_at": int(time.time()),
    }
    CHECKPOINT_FILE.write_text(json.dumps(payload), encoding="utf-8")


def enrich_unknown_ids(token: str, ids: list[str], id_to_username: dict[str, str]) -> None:
    unknown = [x for x in ids if x not in id_to_username]
    if not unknown:
        return
    for group in chunked(unknown, LOOKUP_BATCH):
        payload = request_json("GET", LOOKUP_BY_IDS_URL, token, params={"ids": ",".join(group), "user.fields": "username"})
        for u in payload.get("data", []) or []:
            uid = str(u.get("id", ""))
            uname = str(u.get("username", ""))
            if uid and uname:
                id_to_username[uid] = uname


def main() -> None:
    if not SOURCE_CHECKPOINT.exists():
        raise RuntimeError(f"Missing source checkpoint: {SOURCE_CHECKPOINT}")
    src = json.loads(SOURCE_CHECKPOINT.read_text(encoding="utf-8"))
    username_to_id = {str(k): str(v) for k, v in (src.get("username_to_id") or {}).items()}

    env = load_env()
    token = bearer(env)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    # Canonical full UID set from resolved map.
    uids = sorted(set(username_to_id.values()))
    id_to_username = {v: k for k, v in username_to_id.items()}

    if CHECKPOINT_FILE.exists():
        cp = json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))
        if int(cp.get("total_uids", -1)) == len(uids):
            idx = int(cp.get("idx", 0))
            id_to_username.update({str(k): str(v) for k, v in (cp.get("id_to_username") or {}).items()})
            reply_counter = Counter({str(k): int(v) for k, v in (cp.get("reply_counter") or {}).items()})
            retweet_counter = Counter({str(k): int(v) for k, v in (cp.get("retweet_counter") or {}).items()})
            stats = {str(k): int(v) for k, v in (cp.get("stats") or {}).items()}
            print(f"[resume-uids] idx={idx}/{len(uids)}", flush=True)
        else:
            idx = 0
            reply_counter = Counter()
            retweet_counter = Counter()
            stats = {"users_processed": 0, "users_no_posts": 0, "users_failed": 0, "tweets_scanned": 0, "reply_events": 0, "retweet_events": 0}
            print(f"[start-uids] total_uids={len(uids)}", flush=True)
    else:
        idx = 0
        reply_counter = Counter()
        retweet_counter = Counter()
        stats = {"users_processed": 0, "users_no_posts": 0, "users_failed": 0, "tweets_scanned": 0, "reply_events": 0, "retweet_events": 0}
        print(f"[start-uids] total_uids={len(uids)}", flush=True)

    total = len(uids)
    while idx < total:
        end = min(idx + BATCH_SIZE, total)
        batch = uids[idx:end]
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = [ex.submit(fetch_user, uid, token) for uid in batch]
            for fut in as_completed(futs):
                r = fut.result()
                stats["users_processed"] += int(r.get("processed", 0))
                stats["users_no_posts"] += int(r.get("no_posts", 0))
                stats["users_failed"] += int(r.get("failed", 0))
                stats["tweets_scanned"] += int(r.get("tweets_scanned", 0))
                stats["reply_events"] += int(r.get("reply_events", 0))
                stats["retweet_events"] += int(r.get("retweet_events", 0))
                id_to_username.update(r.get("id_to_username_updates") or {})
                reply_counter.update(r.get("reply_counter") or {})
                retweet_counter.update(r.get("retweet_counter") or {})

        idx = end
        save_checkpoint(idx, uids, id_to_username, reply_counter, retweet_counter, stats)
        print(
            f"[progress-uids] {idx}/{total} users | tweets={stats['tweets_scanned']} "
            f"replies={stats['reply_events']} retweets={stats['retweet_events']} errors={stats['users_failed']}",
            flush=True,
        )

    all_target_ids = list(set(reply_counter.keys()) | set(retweet_counter.keys()))
    enrich_unknown_ids(token, all_target_ids, id_to_username)

    def top_rows(counter: Counter[str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for uid, n in counter.most_common(TOP_N):
            rows.append({"user_id": uid, "username": id_to_username.get(uid, f"id:{uid}"), "count": int(n)})
        return rows

    report = {
        "generated_at": int(time.time()),
        "source_usernames_total": int(src.get("total_usernames", 0)),
        "resolved_user_count": len(username_to_id),
        "processed_user_count": total,
        "stats": stats,
        "top_reply_targets": top_rows(reply_counter),
        "top_retweet_targets": top_rows(retweet_counter),
    }
    OUTPUT_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[done-uids] wrote report: {OUTPUT_FILE}", flush=True)
    print(json.dumps(report["top_reply_targets"], indent=2), flush=True)
    print(json.dumps(report["top_retweet_targets"], indent=2), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[stop] interrupted", flush=True)
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {type(exc).__name__}: {exc}", flush=True)
        sys.exit(1)
