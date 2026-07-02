#!/usr/bin/env python3
"""Rank tracked users by follower count and put the most active on the stream.

Two steps:
  fetch-metrics  Look up public_metrics for stored users (resumable, cached).
  rerank         Pick the top-N by followers and swap them onto the X stream,
                 removing lower-ranked single-user rules to stay under the cap.

Local only. Touches X filtered-stream rules but never posts or replies.
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib  # noqa: E402

DEFAULT_TARGET = 990          # keep a buffer under the 1,000 rule cap
RULES_PER_REQUEST = 100
RULES_PAUSE = 6               # seconds between /rules calls (60/min limit)


def _load_state() -> dict:
    return lib._load_state_data()


def _save_state(state: dict) -> None:
    lib._save_state_data(state)


def cmd_fetch_metrics(args: argparse.Namespace) -> None:
    state = _load_state()
    users = state["users"]
    todo = [
        u
        for u, rec in users.items()
        if not rec.get("sync_error") and "followers" not in (rec.get("metrics") or {})
    ]
    if args.refresh:
        todo = [u for u, rec in users.items() if not rec.get("sync_error")]
    print(f"Fetching metrics for {len(todo)} user(s) (of {len(users)} stored)...", flush=True)

    processed = 0
    for i in range(0, len(todo), 100):
        chunk = todo[i : i + 100]
        params = urllib.parse.urlencode(
            [("usernames", u) for u in chunk]
            + [("user.fields", "public_metrics,name,username")]
        )
        try:
            payload = lib.api_request("GET", f"{lib.USERS_LOOKUP_URL}?{params}")
        except lib.StreamApiError as exc:
            print(f"  lookup error {exc.status}; stopping early so progress is saved", flush=True)
            break

        found = {u["username"].lower(): u for u in payload.get("data", [])}
        for username in chunk:
            rec = users.get(username)
            if rec is None:
                continue
            user = found.get(username)
            if not user:
                rec["sync_error"] = rec.get("sync_error") or "not_found_metrics"
                continue
            pm = user.get("public_metrics", {}) or {}
            rec["metrics"] = {
                "followers": pm.get("followers_count", 0),
                "following": pm.get("following_count", 0),
                "tweets": pm.get("tweet_count", 0),
                "listed": pm.get("listed_count", 0),
            }
            rec.setdefault("metadata", {})["display_name"] = user.get("name", username)
        processed += len(chunk)
        if i % 1000 == 0 or processed >= len(todo):
            _save_state(state)
            print(f"  {processed}/{len(todo)} processed (saved)", flush=True)

    _save_state(state)
    with_metrics = sum(1 for r in users.values() if (r.get("metrics") or {}).get("followers") is not None)
    print(f"Done. Users with metrics: {with_metrics}", flush=True)


def _ranked_usernames(state: dict) -> list[tuple[str, int]]:
    scored = []
    for username, rec in state["users"].items():
        if rec.get("sync_error"):
            continue
        m = rec.get("metrics") or {}
        if "followers" not in m:
            continue
        scored.append((username, int(m.get("followers", 0))))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


def cmd_rerank(args: argparse.Namespace) -> None:
    target = args.target
    state = _load_state()
    ranked = _ranked_usernames(state)
    if not ranked:
        sys.exit("No users have metrics yet. Run: rank_users.py fetch-metrics")

    top = [u for u, _ in ranked[:target]]
    top_set = set(top)
    print(f"Ranked {len(ranked)} users with metrics. Target top {target}.", flush=True)
    print("Top 5 by followers:", flush=True)
    for u, f in ranked[:5]:
        print(f"  @{u}: {f:,} followers", flush=True)

    # Current single-user rules on X
    rules = lib.get_rules(force_refresh=True)
    managed = lib.user_managed_rules(rules)
    current_by_user = {lib.username_from_tag(r["tag"]): r for r in managed if r.get("tag")}
    current_set = set(current_by_user)

    to_remove_users = [u for u in current_set if u not in top_set]
    to_add_users = [u for u in top if u not in current_set]

    print(
        f"\nOn stream now: {len(current_set)} | "
        f"to remove (low rank): {len(to_remove_users)} | "
        f"to add (high rank): {len(to_add_users)}",
        flush=True,
    )

    if args.dry_run:
        print("\n[dry-run] would add (sample):", flush=True)
        for u in to_add_users[:10]:
            f = dict(ranked).get(u, 0)
            print(f"  +@{u} ({f:,} followers)", flush=True)
        print("[dry-run] would remove (sample):", flush=True)
        for u in to_remove_users[:10]:
            print(f"  -@{u}", flush=True)
        return

    # 1) Delete low-ranked rules first to free cap headroom
    remove_ids = [current_by_user[u]["id"] for u in to_remove_users]
    removed = 0
    for i in range(0, len(remove_ids), RULES_PER_REQUEST):
        batch = remove_ids[i : i + RULES_PER_REQUEST]
        lib.api_request("POST", lib.RULES_URL, body={"delete": {"ids": batch}})
        removed += len(batch)
        print(f"  removed {removed}/{len(remove_ids)} low-rank rules", flush=True)
        time.sleep(RULES_PAUSE)
    if to_remove_users:
        # un-mark removed users locally
        for u in to_remove_users:
            rec = state["users"].get(u)
            if rec:
                rec["synced_to_x"] = False
                rec.pop("synced_at", None)
        _save_state(state)
    lib.invalidate_rules_cache()

    # 2) Add high-ranked rules
    add_rules = lib.desired_rules(to_add_users)
    added = 0
    for i in range(0, len(add_rules), RULES_PER_REQUEST):
        batch = add_rules[i : i + RULES_PER_REQUEST]
        payload = lib.api_request("POST", lib.RULES_URL, body={"add": batch})
        created = payload.get("data", []) or []
        synced = [
            lib.username_from_tag(r["tag"])
            for r in created
            if r.get("tag", "").startswith(lib.USER_RULE_TAG_PREFIX)
        ]
        lib.mark_users_synced(synced)
        added += len(created)
        errs = payload.get("errors", []) or []
        print(f"  added {added}/{len(add_rules)} high-rank rules (errors={len(errs)})", flush=True)
        time.sleep(RULES_PAUSE)
    lib.invalidate_rules_cache()

    final = len(lib.user_managed_rules(lib.get_rules(force_refresh=True)))
    print(f"\nDone. Removed {removed}, added {added}. User rules on X now: {final}", flush=True)


def main() -> None:
    lib.load_env()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch-metrics", help="Look up follower metrics for stored users")
    p_fetch.add_argument("--refresh", action="store_true", help="Re-fetch even if cached")
    p_fetch.set_defaults(func=cmd_fetch_metrics)

    p_rerank = sub.add_parser("rerank", help="Swap top-N by followers onto the stream")
    p_rerank.add_argument("--target", type=int, default=DEFAULT_TARGET)
    p_rerank.add_argument("--dry-run", action="store_true")
    p_rerank.set_defaults(func=cmd_rerank)

    args = parser.parse_args()
    try:
        args.func(args)
    except lib.StreamApiError as exc:
        sys.exit(f"X API error {exc.status}: {exc.payload}")


if __name__ == "__main__":
    main()
