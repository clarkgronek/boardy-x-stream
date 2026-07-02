#!/usr/bin/env python3
"""Fetch the accounts a given X user follows (their "following" list).

Resolves one or more usernames to IDs, then walks GET /2/users/:id/following
with pagination and built-in 429 backoff (reused from stream_lib).

Usage:
    python3 scripts/get_following.py _saurabh
    python3 scripts/get_following.py _saurabh XDevelopers --out stream/following.jsonl
    python3 scripts/get_following.py _saurabh --max-pages 5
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
USER_FIELDS = "username,name,description,public_metrics,verified,verified_type,location,created_at"


def fetch_following(user_id: str, *, max_pages: int | None = None, page_size: int = 1000) -> list[dict]:
    following: list[dict] = []
    pagination_token: str | None = None
    page = 0
    while True:
        params = [
            ("max_results", str(page_size)),
            ("user.fields", USER_FIELDS),
        ]
        if pagination_token:
            params.append(("pagination_token", pagination_token))
        url = f"{API_BASE}/users/{user_id}/following?{urllib.parse.urlencode(params)}"
        payload = api_request("GET", url)
        batch = payload.get("data", []) or []
        following.extend(batch)
        page += 1
        print(
            f"[following] {user_id}: page {page} -> +{len(batch)} (total {len(following)})",
            file=sys.stderr,
            flush=True,
        )
        pagination_token = (payload.get("meta") or {}).get("next_token")
        if not pagination_token:
            break
        if max_pages is not None and page >= max_pages:
            print(f"[following] {user_id}: stopping at max_pages={max_pages}", file=sys.stderr)
            break
    return following


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch who an X user follows.")
    parser.add_argument("usernames", nargs="+", help="One or more X usernames/handles")
    parser.add_argument("--out", help="Write results to this JSONL file (one record per source user)")
    parser.add_argument("--max-pages", type=int, default=None, help="Cap pages per user (1000/page)")
    parser.add_argument("--page-size", type=int, default=1000, help="max_results per request (1-1000)")
    args = parser.parse_args()

    load_env()

    targets = [normalize_username(u) for u in args.usernames]
    found, missing = validate_usernames_split(targets)
    if missing:
        print(f"[warn] not found on X: {', '.join(missing)}", file=sys.stderr)
    if not found:
        print("[error] no valid usernames to look up", file=sys.stderr)
        return 1

    out_fh = open(args.out, "w", encoding="utf-8") if args.out else None
    try:
        for username in targets:
            user = found.get(username)
            if not user:
                continue
            user_id = user["id"]
            reported = (user.get("public_metrics") or {}).get("following_count")
            print(
                f"\n=== @{user['username']} ({user.get('name','')}) id={user_id} "
                f"reported following_count={reported} ===",
                flush=True,
            )
            following = fetch_following(user_id, max_pages=args.max_pages, page_size=args.page_size)
            print(f"Retrieved {len(following)} accounts that @{user['username']} follows.", flush=True)

            if out_fh:
                out_fh.write(
                    json.dumps(
                        {
                            "source_username": user["username"],
                            "source_id": user_id,
                            "reported_following_count": reported,
                            "retrieved_count": len(following),
                            "following": following,
                        }
                    )
                    + "\n"
                )
            else:
                for u in following:
                    print(f"  @{u['username']}\t{u.get('name','')}")
    finally:
        if out_fh:
            out_fh.close()
            print(f"\nWrote results to {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
