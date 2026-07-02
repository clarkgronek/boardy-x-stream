#!/usr/bin/env python3
"""Fetch Posts that mention a given X user (their mentions timeline).

Resolves one or more usernames to IDs, then walks GET /2/users/:id/mentions
with pagination and built-in 429 backoff (reused from stream_lib).

Note: the mentions timeline only reaches the ~800 most recent mentions.

Usage:
    python3 scripts/get_mentions.py 000alen
    python3 scripts/get_mentions.py 000alen XDevelopers --out stream/mentions.jsonl
    python3 scripts/get_mentions.py 000alen --max-pages 2
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stream_lib import (  # noqa: E402
    api_request,
    load_env,
    normalize_username,
    validate_usernames_split,
)

API_BASE = "https://api.x.com/2"
TWEET_FIELDS = "created_at,author_id,public_metrics,conversation_id,referenced_tweets,lang"
EXPANSIONS = "author_id"
USER_FIELDS = "username,name,public_metrics,verified,verified_type"


def fetch_mentions(user_id: str, *, max_pages: int | None = None, page_size: int = 100) -> list[dict]:
    mentions: list[dict] = []
    pagination_token: str | None = None
    page = 0
    while True:
        params = [
            ("max_results", str(page_size)),
            ("tweet.fields", TWEET_FIELDS),
            ("expansions", EXPANSIONS),
            ("user.fields", USER_FIELDS),
        ]
        if pagination_token:
            params.append(("pagination_token", pagination_token))
        url = f"{API_BASE}/users/{user_id}/mentions?{urllib.parse.urlencode(params)}"
        payload = api_request("GET", url)
        batch = payload.get("data", []) or []
        authors = {
            u["id"]: u for u in (payload.get("includes", {}) or {}).get("users", []) or []
        }
        for tweet in batch:
            author = authors.get(tweet.get("author_id"))
            if author:
                tweet["author"] = author
        mentions.extend(batch)
        page += 1
        print(
            f"[mentions] {user_id}: page {page} -> +{len(batch)} (total {len(mentions)})",
            file=sys.stderr,
            flush=True,
        )
        pagination_token = (payload.get("meta") or {}).get("next_token")
        if not pagination_token:
            break
        if max_pages is not None and page >= max_pages:
            print(f"[mentions] {user_id}: stopping at max_pages={max_pages}", file=sys.stderr)
            break
    return mentions


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch the mentions timeline for X users.")
    parser.add_argument("usernames", nargs="+", help="X usernames (with or without @)")
    parser.add_argument("--out", type=Path, default=None, help="Output NDJSON path (default: stream/mentions-<user>.jsonl)")
    parser.add_argument("--max-pages", type=int, default=None, help="Stop after N pages of 100")
    args = parser.parse_args()

    load_env()
    usernames = [normalize_username(u) for u in args.usernames]
    found, missing = validate_usernames_split(usernames)
    for name in missing:
        print(f"[mentions] skipping unknown username: {name}", file=sys.stderr)
    if not found:
        print("[mentions] no valid usernames", file=sys.stderr)
        return 1

    for username in usernames:
        user = found.get(username)
        if not user:
            continue
        mentions = fetch_mentions(user["id"], max_pages=args.max_pages)
        out_path = args.out or Path(f"stream/mentions-{username}.jsonl")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if args.out and out_path.exists() else "w"
        with out_path.open(mode, encoding="utf-8") as fh:
            for tweet in mentions:
                fh.write(json.dumps({"mentioned_user": username, "mentioned_user_id": user["id"], **tweet}) + "\n")
        print(f"[mentions] {username}: wrote {len(mentions)} mentions to {out_path}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
