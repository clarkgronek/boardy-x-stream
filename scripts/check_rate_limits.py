#!/usr/bin/env python3
"""Probe the live rate limits attached to your X API credentials and compare
them against the negotiated values in the Partner + Sample Stream doc.

The X API has no "list all my rate limits" endpoint. Instead, every response
carries `x-rate-limit-limit` / `x-rate-limit-remaining` / `x-rate-limit-reset`
headers describing the limit that applies to *your* credentials for *that*
endpoint. This script sends one cheap request per endpoint, reads those
headers, and diffs the observed ceiling against the doc.

- App-context endpoints are probed with the app-only Bearer token.
- User-context endpoints (DMs, analytics) are probed with OAuth 1.0a user creds.
- Mutating POST endpoints are NOT probed (we don't create real resources);
  they're listed as doc-only for reference.

Usage:
    python3 scripts/check_rate_limits.py            # table
    python3 scripts/check_rate_limits.py --json      # raw JSON
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib

API = "https://api.x.com"
# A stable, public account used purely to form valid request paths.
SAMPLE_USER_ID = "2244994945"  # @XDevelopers
SAMPLE_TWEET_ID = "20"  # first ever tweet
TIMEOUT = 12

RATE_HEADER_PREFIXES = ("x-rate-limit", "x-app-limit", "x-user-limit")


# --- OAuth 1.0a (user context) -------------------------------------------------

def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="~")


def _oauth1_header(method: str, url: str, query: dict[str, str]) -> str:
    ck = lib.os.environ.get("X_API_KEY", "")
    cs = lib.os.environ.get("X_API_SECRET", "")
    at = lib.os.environ.get("X_ACCESS_TOKEN", "")
    ats = lib.os.environ.get("X_ACCESS_TOKEN_SECRET", "")
    if not all([ck, cs, at, ats]):
        raise RuntimeError("Missing OAuth1 creds (X_API_KEY/SECRET/ACCESS_TOKEN/SECRET)")

    oauth = {
        "oauth_consumer_key": ck,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": at,
        "oauth_version": "1.0",
    }
    all_params = {**query, **oauth}
    param_str = "&".join(
        f"{_quote(k)}={_quote(all_params[k])}" for k in sorted(all_params)
    )
    base = "&".join([method.upper(), _quote(url), _quote(param_str)])
    signing_key = f"{_quote(cs)}&{_quote(ats)}"
    sig = hmac.new(signing_key.encode(), base.encode(), hashlib.sha1).digest()
    oauth["oauth_signature"] = base64.b64encode(sig).decode()
    header = ", ".join(f'{_quote(k)}="{_quote(v)}"' for k, v in sorted(oauth.items()))
    return f"OAuth {header}"


# --- Probe ---------------------------------------------------------------------

def _extract_rate_headers(headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lk = key.lower()
        if lk.startswith(RATE_HEADER_PREFIXES):
            out[lk] = value
    return out


def probe(method: str, path: str, query: dict | None, auth: str) -> dict:
    query = query or {}
    url = f"{API}{path}"
    full = f"{url}?{urllib.parse.urlencode(query)}" if query else url

    if auth == "user":
        authz = _oauth1_header(method, url, query)
    else:
        authz = f"Bearer {lib.bearer()}"
    req = urllib.request.Request(full, headers={"Authorization": authz}, method=method)

    status = None
    headers = {}
    note = ""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status = resp.status
            headers = _extract_rate_headers(resp.headers)
            # For streaming endpoints, do not drain the body.
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers = _extract_rate_headers(exc.headers or {})
        try:
            body = json.loads(exc.read().decode())
            note = body.get("title") or body.get("detail") or ""
        except Exception:
            note = ""
    except urllib.error.URLError as exc:
        # Streaming endpoints can time out on body read after headers; that's ok
        # only if we never got headers. Treat pure timeouts as "connected".
        note = f"conn: {exc.reason}"
    except TimeoutError:
        note = "timeout (stream stayed open)"

    return {
        "limit": headers.get("x-rate-limit-limit"),
        "remaining": headers.get("x-rate-limit-remaining"),
        "reset": headers.get("x-rate-limit-reset"),
        "all_headers": headers,
        "status": status,
        "note": note,
    }


# --- Endpoint catalog (mirrors partner-sample-stream-rate-limits.md) -----------
# doc_limit is the negotiated ceiling from the PDF (None where the doc has no
# numeric per-window cap). window/scope describe what the number means.

ENDPOINTS = [
    # group, method, label(path as in doc), probe_path, query, auth, doc_limit, window, scope
    ("Full-archive search", "GET", "/2/tweets/counts/recent", "/2/tweets/counts/recent",
     {"query": "from:xdevelopers"}, "app", 500, "15 min", "app"),
    ("Full-archive search", "GET", "/2/tweets/counts/all", "/2/tweets/counts/all",
     {"query": "from:xdevelopers"}, "app", 2500, "15 min", "app"),
    ("Full-archive search", "GET", "/2/tweets/search/all", "/2/tweets/search/all",
     {"query": "from:xdevelopers", "max_results": "10"}, "app", 15000, "15 min", "app"),
    ("Full-archive search", "GET", "/2/tweets/search/recent", "/2/tweets/search/recent",
     {"query": "from:xdevelopers", "max_results": "10"}, "app", 1250, "15 min", "app"),

    ("Filtered stream", "POST", "/2/tweets/search/stream/rules", None, None, "app", 1800, "15 min", "app"),
    ("Filtered stream", "GET", "/2/tweets/search/stream/rules", "/2/tweets/search/stream/rules",
     None, "app", 1800, "15 min", "app"),
    ("Filtered stream", "GET", "/2/tweets/search/stream", "/2/tweets/search/stream",
     None, "app", 300, "15 min", "app"),

    ("Follower graph", "GET", "/2/users", "/2/users",
     {"ids": SAMPLE_USER_ID}, "app", 1500, "15 min", "app"),
    ("Follower graph", "GET", "/2/users/:id/following", f"/2/users/{SAMPLE_USER_ID}/following",
     {"max_results": "1"}, "app", 1000, "15 min", "app"),
    ("Follower graph", "GET", "/2/users/:id/followers", f"/2/users/{SAMPLE_USER_ID}/followers",
     {"max_results": "1"}, "app", 1000, "15 min", "app"),

    ("Timelines", "GET", "/2/users/:id/tweets", f"/2/users/{SAMPLE_USER_ID}/tweets",
     {"max_results": "5"}, "app", 10500, "15 min", "app"),
    ("Timelines", "GET", "/2/users/:id/mentions", f"/2/users/{SAMPLE_USER_ID}/mentions",
     {"max_results": "5"}, "app", 5500, "15 min", "app"),

    ("Volume stream", "GET", "/2/tweets/sample/stream", "/2/tweets/sample/stream",
     None, "app", None, "stream", "app"),

    ("Tweets lookup", "GET", "/2/tweets", "/2/tweets",
     {"ids": SAMPLE_TWEET_ID}, "app", 1250, "15 min", "app"),
    ("Tweets lookup", "GET", "/2/tweets/:id", f"/2/tweets/{SAMPLE_TWEET_ID}",
     None, "app", 1250, "15 min", "app"),

    ("Users lookup", "GET", "/2/users/:id", f"/2/users/{SAMPLE_USER_ID}",
     None, "app", 500, "15 min", "app"),
    ("Users lookup", "GET", "/2/users/by", "/2/users/by",
     {"usernames": "xdevelopers"}, "app", 1250, "15 min", "app"),

    ("Media upload", "GET", "/2/media/upload", "/2/media/upload",
     {"command": "STATUS", "media_id": "1"}, "user", 1000, "15 min", "user+app"),

    # User-context (OAuth1) — per-user limits
    ("Direct Messages lookup", "GET", "/2/dm_events", "/2/dm_events",
     {"max_results": "1"}, "user", 300, "15 min", "per user"),
    ("Analytics", "GET", "/2/users/media/analytics", "/2/users/media/analytics",
     {"ids": SAMPLE_TWEET_ID, "end_time": "2026-06-01T00:00:00Z",
      "start_time": "2026-05-01T00:00:00Z", "granularity": "Day",
      "media.fields": "views"}, "user", 300, "15 min", "user"),
    ("Analytics", "GET", "/2/users/tweets/analytics", "/2/users/tweets/analytics",
     {"ids": SAMPLE_TWEET_ID, "end_time": "2026-06-01T00:00:00Z",
      "start_time": "2026-05-01T00:00:00Z", "granularity": "Day",
      "tweet.fields": "public_metrics"}, "user", 300, "15 min", "user"),

    # Mutating POSTs — not probed (would create data)
    ("Manage Direct Messages", "POST", "/2/dm_conversations/", None, None, "user", 57600, "24 hr", "app"),
    ("Manage Direct Messages", "POST", "/2/dm_conversations/:id/messages", None, None, "user", 57600, "24 hr", "app"),
    ("Media upload", "POST", "/2/media/upload", None, None, "user", 1000, "15 min", "user"),
]


def fmt(value) -> str:
    return "—" if value in (None, "") else str(value)


def compare(doc, observed) -> str:
    if observed is None:
        return "no header"
    try:
        o = int(observed)
    except (TypeError, ValueError):
        return "?"
    if doc is None:
        return "n/a (doc: none)"
    if o == doc:
        return "MATCH"
    if o > doc:
        return f"HIGHER (+{o - doc})"
    return f"LOWER (-{doc - o})"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="emit raw JSON")
    args = ap.parse_args()

    try:
        lib.load_env()
    except FileNotFoundError as exc:
        sys.exit(str(exc))

    results = []
    for (group, method, label, path, query, auth, doc_limit, window, scope) in ENDPOINTS:
        row = {
            "group": group,
            "method": method,
            "endpoint": label,
            "auth": auth,
            "doc_limit": doc_limit,
            "window": window,
            "scope": scope,
        }
        if path is None:
            row.update({"probed": False, "status": None, "observed_limit": None,
                        "remaining": None, "note": "not probed (mutating POST)"})
        else:
            print(f"probing {method:4} {label} ...", file=sys.stderr, flush=True)
            res = probe(method, path, query, auth)
            row.update({
                "probed": True,
                "status": res["status"],
                "observed_limit": res["limit"],
                "remaining": res["remaining"],
                "reset": res["reset"],
                "all_headers": res["all_headers"],
                "note": res["note"],
            })
            time.sleep(0.3)
        row["verdict"] = compare(doc_limit, row.get("observed_limit"))
        results.append(row)

    if args.json:
        print(json.dumps(results, indent=2))
        return

    print()
    header = f"{'METHOD':5} {'ENDPOINT':46} {'DOC':>8} {'KEY':>8} {'REMAIN':>7} {'HTTP':>5}  VERDICT"
    print(header)
    print("-" * len(header))
    current_group = None
    for r in results:
        if r["group"] != current_group:
            current_group = r["group"]
            print(f"\n# {current_group}")
        print(
            f"{r['method']:5} {r['endpoint']:46} "
            f"{fmt(r['doc_limit']):>8} {fmt(r.get('observed_limit')):>8} "
            f"{fmt(r.get('remaining')):>7} {fmt(r.get('status')):>5}  {r['verdict']}"
            + (f"  ({r['note']})" if r.get('note') else "")
        )
    print("\nLegend: DOC = negotiated partner-doc ceiling, KEY = x-rate-limit-limit "
          "observed for your credentials. 'app' rows use the Bearer token; "
          "'user' rows use OAuth1 user context.")


if __name__ == "__main__":
    main()
