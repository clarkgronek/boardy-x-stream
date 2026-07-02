#!/usr/bin/env python3
"""Compute global top reply/retweet targets across the on-stream username set.

Scans stream/usernames/on-stream.txt, looks up user IDs, fetches each user's recent
posts timeline, and aggregates:
  - who these accounts reply to most
  - who these accounts retweet most

This script is resumable via a checkpoint file and writes final output to:
  stream/reports/top_interactions_onstream.json
"""

from __future__ import annotations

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
CHECKPOINT_FILE = REPORT_DIR / "top_interactions_checkpoint.json"
OUTPUT_FILE = REPORT_DIR / "top_interactions_onstream.json"

LOOKUP_BY_USERNAMES_URL = "https://api.x.com/2/users/by"
LOOKUP_BY_IDS_URL = "https://api.x.com/2/users"
USER_POSTS_URL = "https://api.x.com/2/users/{id}/tweets"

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
                "User-Agent": "x-enterprise-top-interactions/1.0",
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
    username_to_id = dict(cached)
    id_to_username: dict[str, str] = {}

    pending = [u for u in usernames if u not in username_to_id]
    if pending:
        print(f"[lookup] resolving {len(pending)} usernames to ids...", flush=True)
    for i, group in enumerate(chunked(pending, LOOKUP_BATCH), start=1):
        payload = request_json(
            "GET",
            LOOKUP_BY_USERNAMES_URL,
            token,
            params={"usernames": ",".join(group), "user.fields": "username"},
        )
        for u in payload.get("data", []) or []:
            uid = str(u.get("id", ""))
            uname = str(u.get("username", ""))
            if uid and uname:
                username_to_id[uname] = uid
                id_to_username[uid] = uname
        if i % 50 == 0:
            print(f"[lookup] batch {i}/{(len(pending) + LOOKUP_BATCH - 1) // LOOKUP_BATCH}", flush=True)

    for uname, uid in username_to_id.items():
        id_to_username[uid] = uname
    return username_to_id, id_to_username


def enrich_unknown_ids(token: str, ids: list[str], id_to_username: dict[str, str]) -> None:
    unknown = [x for x in ids if x not in id_to_username]
    if not unknown:
        return
    print(f"[enrich] resolving {len(unknown)} target ids to usernames...", flush=True)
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
    if not INPUT_FILE.exists():
        raise RuntimeError(f"Input file not found: {INPUT_FILE}")

    env = load_env()
    token = bearer(env)
    usernames = parse_usernames(INPUT_FILE)
    print(f"[start] usernames: {len(usernames)} from {INPUT_FILE}", flush=True)

    cp = load_checkpoint()
    if cp and cp.get("total_usernames") == len(usernames):
        idx = int(cp.get("idx", 0))
        username_to_id = {str(k): str(v) for k, v in (cp.get("username_to_id") or {}).items()}
        id_to_username = {str(k): str(v) for k, v in (cp.get("id_to_username") or {}).items()}
        reply_counter = Counter({str(k): int(v) for k, v in (cp.get("reply_counter") or {}).items()})
        retweet_counter = Counter({str(k): int(v) for k, v in (cp.get("retweet_counter") or {}).items()})
        stats = {str(k): int(v) for k, v in (cp.get("stats") or {}).items()}
        print(f"[resume] checkpoint loaded at index {idx}", flush=True)
    else:
        idx = 0
        username_to_id = {}
        id_to_username = {}
        reply_counter = Counter()
        retweet_counter = Counter()
        stats = {
            "users_with_id": 0,
            "users_processed": 0,
            "users_no_posts": 0,
            "users_failed": 0,
            "tweets_scanned": 0,
            "reply_events": 0,
            "retweet_events": 0,
        }

    username_to_id, resolved = resolve_user_ids(token, usernames, username_to_id)
    id_to_username.update(resolved)
    stats["users_with_id"] = len(username_to_id)
    print(f"[lookup] resolved ids: {len(username_to_id)} / {len(usernames)}", flush=True)

    user_list = [u for u in usernames if u in username_to_id]
    total = len(user_list)

    for pos in range(idx, total):
        uname = user_list[pos]
        uid = username_to_id[uname]
        params = {
            "max_results": 100,
            "tweet.fields": "referenced_tweets,in_reply_to_user_id",
            "expansions": "referenced_tweets.id,referenced_tweets.id.author_id,in_reply_to_user_id",
            "user.fields": "username",
        }
        payload = request_json("GET", USER_POSTS_URL.format(id=uid), token, params=params)
        errors = payload.get("errors") or []
        if errors and not payload.get("data"):
            stats["users_failed"] += 1
            stats["users_processed"] += 1
            if (pos + 1) % SAVE_EVERY == 0:
                save_checkpoint(
                    pos + 1,
                    usernames,
                    username_to_id,
                    id_to_username,
                    reply_counter,
                    retweet_counter,
                    stats,
                )
                print(f"[progress] {pos + 1}/{total} users (failed={stats['users_failed']})", flush=True)
            continue

        includes = payload.get("includes") or {}
        page_users = includes.get("users") or []
        page_tweets = includes.get("tweets") or []
        page_user_map = {str(u.get("id", "")): str(u.get("username", "")) for u in page_users if u.get("id")}
        page_tweet_author = {str(t.get("id", "")): str(t.get("author_id", "")) for t in page_tweets if t.get("id")}

        for k, v in page_user_map.items():
            if v:
                id_to_username[k] = v

        data = payload.get("data") or []
        if not data:
            stats["users_no_posts"] += 1
            stats["users_processed"] += 1
            if (pos + 1) % SAVE_EVERY == 0:
                save_checkpoint(
                    pos + 1,
                    usernames,
                    username_to_id,
                    id_to_username,
                    reply_counter,
                    retweet_counter,
                    stats,
                )
                print(f"[progress] {pos + 1}/{total} users", flush=True)
            continue

        stats["tweets_scanned"] += len(data)

        for t in data:
            refs = t.get("referenced_tweets") or []
            for ref in refs:
                rtype = ref.get("type")
                parent_id = str(ref.get("id", ""))
                if rtype == "replied_to":
                    target_id = str(t.get("in_reply_to_user_id") or "") or page_tweet_author.get(parent_id, "")
                    if target_id and target_id != uid:
                        reply_counter[target_id] += 1
                        stats["reply_events"] += 1
                elif rtype == "retweeted":
                    target_id = page_tweet_author.get(parent_id, "")
                    if target_id and target_id != uid:
                        retweet_counter[target_id] += 1
                        stats["retweet_events"] += 1

        stats["users_processed"] += 1

        if (pos + 1) % SAVE_EVERY == 0:
            save_checkpoint(
                pos + 1,
                usernames,
                username_to_id,
                id_to_username,
                reply_counter,
                retweet_counter,
                stats,
            )
            print(
                f"[progress] {pos + 1}/{total} users | tweets={stats['tweets_scanned']} "
                f"replies={stats['reply_events']} retweets={stats['retweet_events']}",
                flush=True,
            )

    all_target_ids = list(set(reply_counter.keys()) | set(retweet_counter.keys()))
    enrich_unknown_ids(token, all_target_ids, id_to_username)

    def top_rows(counter: Counter[str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for uid, n in counter.most_common(TOP_N):
            rows.append(
                {
                    "user_id": uid,
                    "username": id_to_username.get(uid, f"id:{uid}"),
                    "count": int(n),
                }
            )
        return rows

    report = {
        "generated_at": int(time.time()),
        "source_file": str(INPUT_FILE),
        "source_user_count": len(usernames),
        "resolved_user_count": len(username_to_id),
        "stats": stats,
        "top_reply_targets": top_rows(reply_counter),
        "top_retweet_targets": top_rows(retweet_counter),
    }

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    save_checkpoint(
        total,
        usernames,
        username_to_id,
        id_to_username,
        reply_counter,
        retweet_counter,
        stats,
    )

    print(f"[done] wrote report: {OUTPUT_FILE}", flush=True)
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
