#!/usr/bin/env python3
"""Rank the accounts most commonly followed across the crawled following lists.

Reads the NDJSON produced by ingest_following.py (one row per source user, with
a flattened `following` array) and counts, for each followed account, how many
distinct source users follow it. Optionally filters to accounts under a follower
cap to surface "non-obvious" / niche accounts rather than the mega-accounts
everyone follows.

Usage:
    python3 scripts/analyze_common_following.py stream/x_following_all.ndjson \
        --max-followers 100000 --top 100
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description="Rank most-commonly-followed accounts.")
    ap.add_argument("ndjson", help="Path to NDJSON rows from ingest_following.py")
    ap.add_argument("--max-followers", type=int, default=None,
                    help="Only include target accounts with fewer than this many followers")
    ap.add_argument("--min-followers", type=int, default=None,
                    help="Only include target accounts with at least this many followers")
    ap.add_argument("--top", type=int, default=100, help="How many rows to print")
    ap.add_argument("--exclude-sources", action="store_true",
                    help="Exclude accounts that are themselves in the source list")
    args = ap.parse_args()

    path = Path(args.ndjson)
    if not path.exists():
        raise SystemExit(f"file not found: {path}")

    counts: dict[str, int] = defaultdict(int)
    meta: dict[str, dict] = {}
    source_ids: set[str] = set()
    n_rows = 0

    for line in path.open("r", encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # skip a half-written trailing line (crawler may be appending)
        n_rows += 1
        src = rec.get("source_user_id")
        if src:
            source_ids.add(src)
        seen_this_row: set[str] = set()
        for u in rec.get("following", []) or []:
            uid = u.get("id")
            if not uid or uid in seen_this_row:
                continue
            seen_this_row.add(uid)
            counts[uid] += 1
            # keep the record with the highest followers_count seen (most complete)
            fc = u.get("followers_count") or 0
            prev = meta.get(uid)
            if prev is None or fc > (prev.get("followers_count") or 0):
                meta[uid] = u

    rows = []
    for uid, cnt in counts.items():
        m = meta.get(uid, {})
        fc = m.get("followers_count")
        if args.max_followers is not None and (fc is None or fc >= args.max_followers):
            continue
        if args.min_followers is not None and (fc is None or fc < args.min_followers):
            continue
        if args.exclude_sources and uid in source_ids:
            continue
        rows.append((cnt, uid, m))

    rows.sort(key=lambda r: (-r[0], -(r[2].get("followers_count") or 0)))

    cap = f" (followers < {args.max_followers:,})" if args.max_followers else ""
    print(f"# analyzed {n_rows:,} source rows{cap}")
    print(f"{'#':>4}  {'followed_by':>11}  {'pct':>5}  {'followers':>10}  {'username':<24}  name / url")
    print("-" * 110)
    for i, (cnt, uid, m) in enumerate(rows[:args.top], 1):
        fc = m.get("followers_count")
        fc_s = f"{fc:,}" if isinstance(fc, int) else "?"
        uname = m.get("username") or uid
        pct = cnt / n_rows * 100 if n_rows else 0
        url = m.get("url") or f"https://x.com/{uname}"
        name = (m.get("name") or "").replace("\n", " ")
        print(f"{i:>4}  {cnt:>11}  {pct:>4.1f}%  {fc_s:>10}  @{uname:<23}  {name}  {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
