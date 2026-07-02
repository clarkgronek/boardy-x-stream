#!/usr/bin/env python3
"""Fast concurrent resume runner for top interactions aggregation.

Resumes from stream/reports/top_interactions_checkpoint.json produced by
scripts/top_interactions_full.py, then processes remaining users concurrently.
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
INPUT_FILE = ROOT / "stream" / "usernames" / "on-stream.txt"
REPORT_DIR = ROOT / "stream" / "reports"
CHECKPOINT_FILE = REPORT_DIR / "top_interactions_checkpoint.json"
OUTPUT_FILE = REPORT_DIR / "top_interactions_onstream.json"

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
                "User-Agent": "x-enterprise-top-interactions-fast/1.0",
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


def chunked(seq: list[str], n: int) -> list[list[str]]:
    return [seq[i : i + n] for i in range(0, len(seq), n)]


def save_checkpoint(
    idx: int,
    usernames: list[str],
    username_to_id: dict[str, str],
    id_to_username: dict[str, str],
    reply_counter: Counter[str],
    retweet_counter: Counter[str],
    stats: dict[str, int],
) -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "idx": idx,
        "total_usernames": len(usernames),
        "username_to_id": username_to_id,
        "id_to_username": id_to_username,
        "reply_counter": dict(reply_counter),
        "retweet_counter": dict(retweet_counter),
        "stats": stats,
        "updated_at": int(time.time()),
    }
    CHECKPOINT_FILE.write_text(json.dumps(payload), encoding="utf-8")


def load_checkpoint() -> dict[str, Any]:
    if not CHECKPOINT_FILE.exists():
        raise RuntimeError(f"Checkpoint missing: {CHECKPOINT_FILE}")
    return json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))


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


def main() -> None:
    env = load_env()
    token = bearer(env)
    usernames = parse_usernames(INPUT_FILE)
    cp = load_checkpoint()

    if int(cp.get("total_usernames", -1)) != len(usernames):
        raise RuntimeError("Checkpoint username count mismatch.")

    idx = int(cp.get("idx", 0))
    username_to_id = {str(k): str(v) for k, v in (cp.get("username_to_id") or {}).items()}
    id_to_username = {str(k): str(v) for k, v in (cp.get("id_to_username") or {}).items()}
    reply_counter = Counter({str(k): int(v) for k, v in (cp.get("reply_counter") or {}).items()})
    retweet_counter = Counter({str(k): int(v) for k, v in (cp.get("retweet_counter") or {}).items()})
    stats = {str(k): int(v) for k, v in (cp.get("stats") or {}).items()}

    user_list = [u for u in usernames if u in username_to_id]
    total = len(user_list)
    print(f"[resume-fast] idx={idx} / {total} users, workers={WORKERS}", flush=True)

    while idx < total:
        end = min(idx + BATCH_SIZE, total)
        batch = user_list[idx:end]
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = [ex.submit(fetch_user, username_to_id[u], token) for u in batch]
            for fut in as_completed(futs):
                r = fut.result()
                stats["users_processed"] = stats.get("users_processed", 0) + int(r.get("processed", 0))
                stats["users_no_posts"] = stats.get("users_no_posts", 0) + int(r.get("no_posts", 0))
                stats["users_failed"] = stats.get("users_failed", 0) + int(r.get("failed", 0))
                stats["tweets_scanned"] = stats.get("tweets_scanned", 0) + int(r.get("tweets_scanned", 0))
                stats["reply_events"] = stats.get("reply_events", 0) + int(r.get("reply_events", 0))
                stats["retweet_events"] = stats.get("retweet_events", 0) + int(r.get("retweet_events", 0))

                for k, v in (r.get("id_to_username_updates") or {}).items():
                    if v:
                        id_to_username[k] = v
                reply_counter.update(r.get("reply_counter") or {})
                retweet_counter.update(r.get("retweet_counter") or {})

        idx = end
        save_checkpoint(
            idx,
            usernames,
            username_to_id,
            id_to_username,
            reply_counter,
            retweet_counter,
            stats,
        )
        print(
            f"[progress-fast] {idx}/{total} users | tweets={stats.get('tweets_scanned',0)} "
            f"replies={stats.get('reply_events',0)} retweets={stats.get('retweet_events',0)} "
            f"errors={stats.get('users_failed',0)}",
            flush=True,
        )

    all_target_ids = list(set(reply_counter.keys()) | set(retweet_counter.keys()))
    enrich_unknown_ids(token, all_target_ids, id_to_username)

    def top_rows(counter: Counter[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for uid, n in counter.most_common(TOP_N):
            out.append({"user_id": uid, "username": id_to_username.get(uid, f"id:{uid}"), "count": int(n)})
        return out

    report = {
        "generated_at": int(time.time()),
        "source_file": str(INPUT_FILE),
        "source_user_count": len(usernames),
        "resolved_user_count": len(username_to_id),
        "processed_user_count": len(user_list),
        "stats": stats,
        "top_reply_targets": top_rows(reply_counter),
        "top_retweet_targets": top_rows(retweet_counter),
    }
    OUTPUT_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"[done-fast] wrote report: {OUTPUT_FILE}", flush=True)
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
