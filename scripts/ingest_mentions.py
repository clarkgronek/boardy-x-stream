#!/usr/bin/env python3
"""Bulk-scrape X mentions timelines for many handles into NDJSON.

Modeled on ingest_following.py: stdlib only, resumable (skips handles already
in the output file), concurrent workers, client-side rate pacing to avoid 429s.

Each output line is one source user:
  {
    "mentioned_user": "...", "mentioned_user_id": "...", "mentioned_name": "...",
    "mention_count": <int>,
    "mentions": [ {id,text,created_at,author_id,author,public_metrics,
                   referenced_tweets,conversation_id,lang}, ... ]
  }

Users with zero mentions still get a row (mention_count=0) so resume works.
The mentions timeline reaches at most the ~800 most recent mentions per user.

Usage:
    python3 scripts/ingest_mentions.py --handles 000alen --out stream/x_mentions_rows.ndjson
    python3 scripts/ingest_mentions.py --input stream/usernames/all.txt \
        --out stream/x_mentions_rows.ndjson --rate 5000 --workers 30
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ingest_following import RateLimiter, load_targets, already_done  # noqa: E402
from stream_lib import (  # noqa: E402
    api_request,
    load_env,
    validate_usernames_split,
)

API_BASE = "https://api.x.com/2"
TWEET_FIELDS = "created_at,author_id,public_metrics,conversation_id,referenced_tweets,lang"
EXPANSIONS = "author_id"
USER_FIELDS = "username,name,public_metrics,verified,verified_type"
VALID_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def fetch_mentions(user_id: str, *, max_pages: int | None = None, page_size: int = 100,
                   limiter: "RateLimiter | None" = None) -> list[dict]:
    out: list[dict] = []
    token: str | None = None
    page = 0
    while True:
        params = [
            ("max_results", str(page_size)),
            ("tweet.fields", TWEET_FIELDS),
            ("expansions", EXPANSIONS),
            ("user.fields", USER_FIELDS),
        ]
        if token:
            params.append(("pagination_token", token))
        url = f"{API_BASE}/users/{user_id}/mentions?{urllib.parse.urlencode(params)}"
        if limiter is not None:
            limiter.acquire()
        payload = api_request("GET", url)
        batch = payload.get("data", []) or []
        authors = {
            u["id"]: u for u in (payload.get("includes", {}) or {}).get("users", []) or []
        }
        for tweet in batch:
            author = authors.get(tweet.get("author_id"))
            if author:
                tweet["author"] = author
        out.extend(batch)
        page += 1
        token = (payload.get("meta") or {}).get("next_token")
        if not token:
            break
        if max_pages is not None and page >= max_pages:
            break
    return out


def build_row(source_user: dict, mentions: list[dict]) -> dict:
    return {
        "mentioned_user": source_user.get("username", "").lower(),
        "mentioned_user_id": source_user["id"],
        "mentioned_name": source_user.get("name"),
        "mention_count": len(mentions),
        "mentions": mentions,
    }


def mentions_already_done(out_path: Path) -> set[str]:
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
            if rec.get("mentioned_user"):
                done.add(rec["mentioned_user"].lower())
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape X mentions timelines into NDJSON rows.")
    ap.add_argument("--input", help="File with one handle per line")
    ap.add_argument("--handles", nargs="*", help="Inline handles")
    ap.add_argument("--out", required=True, help="NDJSON output path (append + resume)")
    ap.add_argument("--max-pages", type=int, default=None, help="Cap pages per user (100/page)")
    ap.add_argument("--workers", type=int, default=30,
                    help="Concurrent users to crawl (each paginates sequentially)")
    ap.add_argument("--rate", type=int, default=5000,
                    help="Max mentions requests per 15-min window (observed limit 5500; 0 = unlimited)")
    ap.add_argument("--refresh", action="store_true", help="Re-scrape even if already in --out")
    args = ap.parse_args()

    load_env()
    targets = load_targets(args)
    if not targets:
        print("[error] no handles provided (use --input or --handles)", file=sys.stderr)
        return 1

    # Drop garbage lines (e.g. free-text notes in the source file) that aren't
    # syntactically valid X handles — they'd break the batched users/by lookup.
    bad = [t for t in targets if not VALID_HANDLE.match(t)]
    if bad:
        print(f"[warn] skipping {len(bad)} syntactically invalid handles", file=sys.stderr, flush=True)
        targets = [t for t in targets if VALID_HANDLE.match(t)]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = set() if args.refresh else mentions_already_done(out_path)
    pending = [t for t in targets if t not in done]
    print(f"[plan] {len(targets)} targets, {len(done)} already done, {len(pending)} to scrape",
          file=sys.stderr, flush=True)

    resolved: dict[str, dict] = {}
    for i in range(0, len(pending), 100):
        chunk = pending[i:i + 100]
        found, missing = validate_usernames_split(chunk)
        resolved.update(found)
        if missing:
            print(f"[warn] not found ({len(missing)}): {', '.join(missing[:5])}...",
                  file=sys.stderr, flush=True)

    crawlable = [h for h in pending if resolved.get(h)]
    print(f"[plan] {len(crawlable)} resolved handles to crawl", file=sys.stderr, flush=True)
    written = 0
    write_lock = threading.Lock()
    limiter = RateLimiter(args.rate) if args.rate and args.rate > 0 else None
    if limiter is not None:
        print(f"[rate] pacing to {args.rate} req/15min "
              f"(~{limiter.min_interval:.2f}s between requests)", file=sys.stderr, flush=True)

    def scrape(handle: str) -> dict:
        user = resolved[handle]
        mentions = fetch_mentions(user["id"], max_pages=args.max_pages, limiter=limiter)
        return build_row(user, mentions)

    workers = max(1, args.workers)
    with out_path.open("a", encoding="utf-8") as fh:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(scrape, h): h for h in crawlable}
            for fut in as_completed(futures):
                handle = futures[fut]
                try:
                    row = fut.result()
                except Exception as exc:
                    print(f"[error] @{handle}: {exc}", file=sys.stderr, flush=True)
                    continue
                with write_lock:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    fh.flush()
                    written += 1
                    print(f"[done] @{handle}: {row['mention_count']} mentions "
                          f"({written}/{len(crawlable)})", file=sys.stderr, flush=True)

    print(f"[complete] wrote {written} rows to {out_path} ({workers} workers)",
          file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
