#!/usr/bin/env python3
"""Manage X filtered-stream rules for a list of users."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib

ROOT = lib.ROOT
USERS_FILE = lib.USERS_FILE
STREAM_URL = lib.STREAM_URL


def cmd_validate(_: argparse.Namespace) -> None:
    users = lib.load_state_usernames() or _load_users_file()
    found = lib.validate_usernames(users)
    print(f"Validated {len(found)} user(s):")
    for username in users:
        user = found[username]
        metrics = user.get("public_metrics", {})
        print(f"  @{user['username']} ({user.get('name', '')}) — followers {metrics.get('followers_count', '?')}")


def _load_users_file() -> list[str]:
    if not USERS_FILE.exists():
        sys.exit(f"Missing {USERS_FILE}")
    names = []
    for line in USERS_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        names.append(lib.normalize_username(line))
    if not names:
        sys.exit(f"No usernames in {USERS_FILE}. Add one username per line.")
    return names


def cmd_stored(_: argparse.Namespace) -> None:
    summary = lib.get_store_summary()
    pending_set = set(summary["pending_usernames"])
    print(
        f"Stored: {summary['total_stored']} | "
        f"Pending X sync: {summary['pending_sync_to_x']} | "
        f"On stream: {summary['synced_to_x']}"
    )
    for username in summary["usernames"]:
        status = "pending" if username in pending_set else "on stream"
        print(f"  @{username} ({status})")


def cmd_sync(args: argparse.Namespace) -> None:
    pending = lib.pending_sync_usernames()
    if not pending:
        print("Nothing pending — all stored usernames are already on the X stream.")
        return
    batch = pending[: args.limit] if args.limit else pending
    print(f"Syncing {len(batch)} username(s) to X filtered stream...", flush=True)
    result = lib.apply_stream_changes(
        mode="patch",
        to_add=batch,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print(f"Would add {len(result.get('would_add', []))} rule(s)")
        for rule in result.get("would_add", [])[:5]:
            print(f"  {rule.get('tag')}: {rule.get('value')}")
        if len(result.get("would_add", [])) > 5:
            print(f"  ... and {len(result['would_add']) - 5} more")
        return
    added = result.get("added_rules", [])
    print(f"Added {len(added)} rule(s) to X.")
    synced = result.get("synced_usernames", [])
    print(f"Marked {len(synced)} username(s) as on-stream.")
    if invalid := result.get("invalid_usernames"):
        print(f"Skipped {len(invalid)} invalid username(s) (not found on X).")
    summary = lib.get_store_summary()
    print(
        f"Remaining pending: {summary['pending_sync_to_x']} | "
        f"On stream: {summary['synced_to_x']} | "
        f"Invalid: {summary['invalid']}"
    )


def cmd_sync_all(args: argparse.Namespace) -> None:
    batch_size = args.batch_size
    pause = args.pause
    run = 0
    total_added = 0
    total_invalid = 0

    while True:
        pending = lib.pending_sync_usernames()
        if not pending:
            print(
                f"\nSync complete. Added {total_added} rule(s) across {run} batch(es). "
                f"Skipped {total_invalid} invalid username(s)."
            )
            summary = lib.get_store_summary()
            print(
                f"On stream: {summary['synced_to_x']} | "
                f"Invalid: {summary['invalid']}"
            )
            return

        run += 1
        batch = pending[:batch_size]
        print(
            f"\n[batch {run}] Syncing {len(batch)} username(s) "
            f"({len(pending)} pending total)..."
        )

        try:
            result = lib.apply_stream_changes(
                mode="patch",
                to_add=batch,
                dry_run=args.dry_run,
            )
        except lib.StreamApiError as exc:
            if exc.status == 429:
                wait = args.rate_limit_sleep
                print(f"Rate limited (429). Sleeping {wait}s before retry...")
                time.sleep(wait)
                continue
            raise

        if args.dry_run:
            would_add = result.get("would_add", [])
            total_added += len(would_add)
            print(f"Would add {len(would_add)} rule(s) this batch.")
            pending = lib.pending_sync_usernames()
            if len(pending) <= batch_size:
                print(f"Dry run finished — would process {total_added} rule(s) total.")
                return
            if pause:
                time.sleep(pause)
            continue

        added = len(result.get("added_rules", []))
        invalid = len(result.get("invalid_usernames", []))
        total_added += added
        total_invalid += invalid
        print(f"Added {added} rule(s). Invalid skipped: {invalid}.")
        summary = lib.get_store_summary()
        print(
            f"Remaining pending: {summary['pending_sync_to_x']} | "
            f"On stream: {summary['synced_to_x']}"
        )

        if pause:
            time.sleep(pause)


def cmd_import(args: argparse.Namespace) -> None:
    path = Path(args.file).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        sys.exit(f"File not found: {path}")
    result = lib.import_users_from_file(path)
    print(f"Imported {result['total']} username(s) from {result['imported_from']}")
    print(
        f"On stream: {result['on_stream']} | Pending: {result['pending']} | "
        f"Invalid: {result['invalid']}"
    )
    if result.get("preserved_sync_flags"):
        print(f"Preserved {result['preserved_sync_flags']} already-synced flag(s) from prior state.")


def cmd_export(args: argparse.Namespace) -> None:
    result = lib.export_username_files(include_x_rules=args.from_x)
    print("Exported username lists:")
    for key, path in result["files"].items():
        print(f"  {key}: {path}")
    print(
        f"Counts — all: {result['all']} | on stream: {result['on_stream']} | "
        f"pending: {result['pending']} | invalid: {result['invalid']}"
    )


def cmd_rules(_: argparse.Namespace) -> None:
    rules = lib.get_rules()
    if not rules:
        print("No active stream rules.")
        return
    print(f"{len(rules)} active rule(s):")
    for rule in rules:
        tag = rule.get("tag") or "(no tag)"
        print(f"  [{rule['id']}] {tag}: {rule['value']}")


def cmd_setup(args: argparse.Namespace) -> None:
    usernames = _load_users_file()
    result = lib.apply_stream_changes(
        mode="sync",
        usernames=usernames,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print("Dry run — no API changes.")
        print(f"Target users ({len(usernames)}): {', '.join('@' + u for u in usernames)}")
        print(f"Would add {len(result.get('would_add', []))} rule(s)")
        return

    print(f"Synced {len(result['tracked_users'])} user(s).")
    for rule in result.get("added_rules", []):
        print(f"  added [{rule['id']}] {rule.get('tag')}: {rule['value']}")
    if result.get("removed_rule_ids"):
        print(f"  removed {len(result['removed_rule_ids'])} stale rule(s)")


def cmd_listen(args: argparse.Namespace) -> None:
    params = urllib.parse.urlencode(
        {
            "tweet.fields": "created_at,author_id,public_metrics,lang",
            "expansions": "author_id",
            "user.fields": "username,name",
        }
    )
    url = f"{STREAM_URL}?{params}"
    headers = {"Authorization": f"Bearer {lib.bearer()}"}
    print("Connecting to filtered stream (Ctrl+C to stop)...")
    print("Only posts matching your active rules will appear.\n")

    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=90) as resp:
        buffer = b""
        while True:
            chunk = resp.read(1)
            if not chunk:
                raise SystemExit("Stream closed by server — reconnect to continue.")
            buffer += chunk
            if buffer.endswith(b"\r\n"):
                line = buffer.strip()
                buffer = b""
                if not line:
                    continue
                event = json.loads(line.decode())
                data = event.get("data", {})
                users = {u["id"]: u for u in event.get("includes", {}).get("users", [])}
                author = users.get(data.get("author_id", ""), {})
                username = author.get("username", data.get("author_id", "?"))
                tags = ", ".join(r.get("tag", r.get("id", "?")) for r in event.get("matching_rules", []))
                text = data.get("text", "").replace("\n", " ")
                print(f"@{username} [{tags}] {text[:200]}")
                if args.raw:
                    print(json.dumps(event, indent=2))


def main() -> None:
    try:
        lib.load_env()
    except FileNotFoundError as exc:
        sys.exit(str(exc))

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_validate = sub.add_parser("validate", help="Check usernames exist on X")
    p_validate.set_defaults(func=cmd_validate)

    p_stored = sub.add_parser("stored", help="List locally stored usernames")
    p_stored.set_defaults(func=cmd_stored)

    p_sync = sub.add_parser("sync", help="Phase 2: push pending usernames to X stream")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--limit", type=int, help="Max usernames to sync this run (e.g. 100)")
    p_sync.set_defaults(func=cmd_sync)

    p_sync_all = sub.add_parser(
        "sync-all",
        help="Loop sync until all pending usernames are on the X stream",
    )
    p_sync_all.add_argument("--dry-run", action="store_true")
    p_sync_all.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Usernames per batch (default: 500)",
    )
    p_sync_all.add_argument(
        "--pause",
        type=float,
        default=2.0,
        help="Seconds to wait between successful batches (default: 2)",
    )
    p_sync_all.add_argument(
        "--rate-limit-sleep",
        type=int,
        default=90,
        help="Seconds to wait after a 429 rate limit (default: 90)",
    )
    p_sync_all.set_defaults(func=cmd_sync_all)

    p_import = sub.add_parser("import", help="Load usernames from a txt file into local store")
    p_import.add_argument(
        "--file",
        default="stream/users.txt",
        help="Path to txt file (one username per line)",
    )
    p_import.set_defaults(func=cmd_import)

    p_export = sub.add_parser("export", help="Write usernames to stream/usernames/*.txt")
    p_export.add_argument(
        "--from-x",
        action="store_true",
        help="Also refresh on-stream list from current X rules",
    )
    p_export.set_defaults(func=cmd_export)

    p_rules = sub.add_parser("rules", help="List active X stream rules")
    p_rules.set_defaults(func=cmd_rules)

    p_setup = sub.add_parser("setup", help="Sync from: rules for users.txt entries")
    p_setup.add_argument("--dry-run", action="store_true", help="Show planned changes only")
    p_setup.set_defaults(func=cmd_setup)

    p_listen = sub.add_parser("listen", help="Connect to the filtered stream")
    p_listen.add_argument("--raw", action="store_true", help="Print full JSON payloads")
    p_listen.set_defaults(func=cmd_listen)

    args = parser.parse_args()
    try:
        args.func(args)
    except lib.StreamApiError as exc:
        sys.exit(f"X API error: {json.dumps(exc.payload, indent=2)}")


if __name__ == "__main__":
    main()
