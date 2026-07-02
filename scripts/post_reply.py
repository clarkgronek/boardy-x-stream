#!/usr/bin/env python3
"""Post a reply to a tweet using OAuth 1.0a user context.

This is a real, production action — it publishes a public reply from the
authenticated account. Usage:

    python3 scripts/post_reply.py --in-reply-to <tweet_id> --text "..."
    python3 scripts/post_reply.py --whoami        # just print the posting account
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
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib

API = "https://api.x.com"
# Append-only record of replies actually posted, consumed by the report page.
REPLIES_FILE = lib.ROOT / "stream" / "replies.jsonl"


def _log_reply(record: dict) -> None:
    REPLIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with REPLIES_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="~")


def _oauth1_header(method: str, url: str, query: dict[str, str] | None = None) -> str:
    import os
    ck = os.environ.get("X_API_KEY", "")
    cs = os.environ.get("X_API_SECRET", "")
    at = os.environ.get("X_ACCESS_TOKEN", "")
    ats = os.environ.get("X_ACCESS_TOKEN_SECRET", "")
    if not all([ck, cs, at, ats]):
        raise RuntimeError("Missing OAuth1 creds in .env (need X_API_KEY/SECRET/ACCESS_TOKEN/SECRET)")
    query = query or {}
    oauth = {
        "oauth_consumer_key": ck,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": at,
        "oauth_version": "1.0",
    }
    all_params = {**query, **oauth}
    param_str = "&".join(f"{_quote(k)}={_quote(all_params[k])}" for k in sorted(all_params))
    base = "&".join([method.upper(), _quote(url), _quote(param_str)])
    signing_key = f"{_quote(cs)}&{_quote(ats)}"
    sig = hmac.new(signing_key.encode(), base.encode(), hashlib.sha1).digest()
    oauth["oauth_signature"] = base64.b64encode(sig).decode()
    return "OAuth " + ", ".join(f'{_quote(k)}="{_quote(v)}"' for k, v in sorted(oauth.items()))


def _request(method: str, path: str, body: dict | None = None) -> dict:
    url = f"{API}{path}"
    headers = {"Authorization": _oauth1_header(method, url)}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()
        raise SystemExit(f"X API {exc.code}: {detail}")


def whoami() -> dict:
    return _request("GET", "/2/users/me").get("data", {})


def post_reply(tweet_id: str, text: str) -> dict:
    body = {"text": text, "reply": {"in_reply_to_tweet_id": tweet_id}}
    return _request("POST", "/2/tweets", body=body).get("data", {})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--in-reply-to", dest="tweet_id")
    ap.add_argument("--text")
    ap.add_argument("--whoami", action="store_true")
    args = ap.parse_args()

    lib.load_env()
    me = whoami()
    print(f"posting account: @{me.get('username')} ({me.get('name')}) id={me.get('id')}")
    if args.whoami:
        return
    if not args.tweet_id or not args.text:
        raise SystemExit("Provide --in-reply-to <id> and --text \"...\"")
    if len(args.text) > 280:
        raise SystemExit(f"Reply is {len(args.text)} chars (>280).")
    result = post_reply(args.tweet_id, args.text)
    rid = result.get("id")
    _log_reply({
        "in_reply_to": args.tweet_id,
        "reply_id": rid,
        "text": args.text,
        "account": me.get("username"),
        "account_id": me.get("id"),
        "posted_at": datetime.now(timezone.utc).isoformat(),
    })
    print(f"posted reply id: {rid}")
    print(f"url: https://x.com/{me.get('username')}/status/{rid}")


if __name__ == "__main__":
    main()
