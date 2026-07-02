#!/usr/bin/env python3
"""Scrape X "following" lists and emit rows shaped for growth.x_following.

Pipeline for mapping followings of many accounts (e.g. a 20k handle list) into
the Supabase table `growth.x_following` (one row per source user, following
list stored as JSONB).

Design goals:
  * stdlib only (Python 3.9+, urllib) — reuses stream_lib auth + 429 backoff
  * resumable: skips usernames already written to the output file
  * idempotent shape: matches the existing growth.x_following convention

Output: NDJSON, one object per source user, ready to upsert into Postgres:
  {
    "source_user_id": "...", "source_username": "...", "source_name": "...",
    "following_count": <int>,
    "following_ids": [...], "following_usernames": [...],
    "following": [ {id,url,name,location,username,verified,created_at,
                    description,tweet_count,followers_count,following_count}, ... ]
  }

Usage:
    # scrape a single handle
    python3 scripts/ingest_following.py --handles _saurabh --out stream/x_following_rows.ndjson

    # scrape a 20k list (one handle per line), resuming if interrupted
    python3 scripts/ingest_following.py --input stream/targets.txt --out stream/x_following_rows.ndjson

    # then load stream/x_following_rows.ndjson into growth.x_following
    # (via Supabase MCP batches, or psql \\copy + jsonb transform)
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


class RateLimiter:
    """Thread-safe minimum-interval limiter to stay under an X API window cap.

    Assigns each caller a spaced-out time slot so total request starts never
    exceed max_per_window per window_seconds, avoiding 429s entirely.
    """

    def __init__(self, max_per_window: int, window_seconds: float = 900.0):
        self.min_interval = window_seconds / max_per_window if max_per_window > 0 else 0.0
        self._lock = threading.Lock()
        self._next_time = 0.0

    def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._next_time)
            self._next_time = scheduled + self.min_interval
        wait = scheduled - time.monotonic()
        if wait > 0:
            time.sleep(wait)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stream_lib import (  # noqa: E402
    api_request,
    load_env,
    normalize_username,
    validate_usernames_split,
)

API_BASE = "https://api.x.com/2"
# url is included so the flattened object matches the existing table convention.
USER_FIELDS = "username,name,description,public_metrics,verified,created_at,location,url"


def flatten_user(u: dict) -> dict:
    """Match the object shape already stored in growth.x_following.following."""
    pm = u.get("public_metrics") or {}
    return {
        "id": u.get("id"),
        "url": u.get("url"),
        "name": u.get("name"),
        "location": u.get("location"),
        "username": u.get("username"),
        "verified": u.get("verified"),
        "created_at": u.get("created_at"),
        "description": u.get("description"),
        "tweet_count": pm.get("tweet_count"),
        "followers_count": pm.get("followers_count"),
        "following_count": pm.get("following_count"),
    }


def fetch_following(user_id: str, *, max_pages: int | None = None, page_size: int = 1000,
                    limiter: "RateLimiter | None" = None) -> list[dict]:
    out: list[dict] = []
    token: str | None = None
    page = 0
    while True:
        params = [("max_results", str(page_size)), ("user.fields", USER_FIELDS)]
        if token:
            params.append(("pagination_token", token))
        url = f"{API_BASE}/users/{user_id}/following?{urllib.parse.urlencode(params)}"
        if limiter is not None:
            limiter.acquire()
        payload = api_request("GET", url)
        batch = payload.get("data", []) or []
        out.extend(batch)
        page += 1
        print(f"[following] {user_id}: page {page} +{len(batch)} (total {len(out)})",
              file=sys.stderr, flush=True)
        token = (payload.get("meta") or {}).get("next_token")
        if not token:
            break
        if max_pages is not None and page >= max_pages:
            break
    return out


def build_row(source_user: dict, following: list[dict]) -> dict:
    flat = [flatten_user(u) for u in following]
    return {
        "source_user_id": source_user["id"],
        "source_username": source_user.get("username"),
        "source_name": source_user.get("name"),
        "following_count": len(flat),
        "following_ids": [f["id"] for f in flat],
        "following_usernames": [f["username"] for f in flat],
        "following": flat,
    }


def load_targets(args) -> list[str]:
    names: list[str] = []
    if args.input:
        for line in Path(args.input).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                names.append(normalize_username(line))
    names.extend(normalize_username(h) for h in (args.handles or []))
    # dedupe, preserve order
    seen: set[str] = set()
    uniq = []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq


def already_done(out_path: Path) -> set[str]:
    done: set[str] = set()
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("source_username"):
                done.add(rec["source_username"].lower())
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape X following lists into growth.x_following rows.")
    ap.add_argument("--input", help="File with one handle per line (e.g. 20k list)")
    ap.add_argument("--handles", nargs="*", help="Inline handles")
    ap.add_argument("--out", required=True, help="NDJSON output path (append + resume)")
    ap.add_argument("--max-pages", type=int, default=None, help="Cap pages per user (1000/page)")
    ap.add_argument("--workers", type=int, default=20,
                    help="Concurrent users to crawl in parallel (each user paginates sequentially)")
    ap.add_argument("--rate", type=int, default=0,
                    help="Max API requests per 15-min window (client-side pacer to avoid 429s; "
                         "0 = unlimited). Set to ~950 for the 1000/15min enterprise following limit.")
    ap.add_argument("--refresh", action="store_true", help="Re-scrape even if already in --out")
    args = ap.parse_args()

    load_env()
    targets = load_targets(args)
    if not targets:
        print("[error] no handles provided (use --input or --handles)", file=sys.stderr)
        return 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = set() if args.refresh else already_done(out_path)
    pending = [t for t in targets if t not in done]
    print(f"[plan] {len(targets)} targets, {len(done)} already done, {len(pending)} to scrape",
          file=sys.stderr, flush=True)

    # Resolve handles -> user objects in batches of 100.
    resolved: dict[str, dict] = {}
    for i in range(0, len(pending), 100):
        chunk = pending[i:i + 100]
        found, missing = validate_usernames_split(chunk)
        resolved.update(found)
        if missing:
            print(f"[warn] not found: {', '.join(missing)}", file=sys.stderr, flush=True)

    crawlable = [h for h in pending if resolved.get(h)]
    written = 0
    write_lock = threading.Lock()
    limiter = RateLimiter(args.rate) if args.rate and args.rate > 0 else None
    if limiter is not None:
        print(f"[rate] pacing to {args.rate} req/15min "
              f"(~{limiter.min_interval:.2f}s between requests)", file=sys.stderr, flush=True)

    def scrape(handle: str) -> dict | None:
        user = resolved[handle]
        following = fetch_following(user["id"], max_pages=args.max_pages, limiter=limiter)
        return build_row(user, following)

    workers = max(1, args.workers)
    with out_path.open("a", encoding="utf-8") as fh:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(scrape, h): h for h in crawlable}
            for fut in as_completed(futures):
                handle = futures[fut]
                try:
                    row = fut.result()
                except Exception as exc:  # keep going; one bad user shouldn't kill the run
                    print(f"[error] @{handle}: {exc}", file=sys.stderr, flush=True)
                    continue
                # Serialize file writes so concurrent rows can't interleave.
                with write_lock:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    fh.flush()
                    written += 1
                    print(f"[done] @{handle}: {row['following_count']} following "
                          f"({written}/{len(crawlable)})", file=sys.stderr, flush=True)

    print(f"[complete] wrote {written} rows to {out_path} ({workers} workers)",
          file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
