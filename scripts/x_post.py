#!/usr/bin/env python3
"""OAuth 1.0a user-context client for posting to X (Twitter).

Stdlib-only. Signs requests with HMAC-SHA1 per RFC 5849 using the four
X_* user creds in .env. For a JSON POST body the body is NOT part of the
signature base string — only oauth_* params (and any query params) are signed.

    python3 scripts/x_post.py --whoami
    python3 scripts/x_post.py --self-test   # posts + deletes one throwaway tweet
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stream_lib as lib  # noqa: E402

API = "https://api.twitter.com"


class XPostError(RuntimeError):
    """Raised when an X write/read call fails. `.status` carries the HTTP code."""

    def __init__(self, message: str, status: int | None = None, detail: str = ""):
        super().__init__(message)
        self.status = status
        self.detail = detail


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="~")


def _oauth1_header(method: str, url: str, query: dict[str, str] | None = None) -> str:
    ck = os.environ.get("X_API_KEY", "")
    cs = os.environ.get("X_API_SECRET", "")
    at = os.environ.get("X_ACCESS_TOKEN", "")
    ats = os.environ.get("X_ACCESS_TOKEN_SECRET", "")
    if not all([ck, cs, at, ats]):
        raise XPostError(
            "Missing OAuth1 creds in .env "
            "(need X_API_KEY/X_API_SECRET/X_ACCESS_TOKEN/X_ACCESS_TOKEN_SECRET)"
        )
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


def _request(
    method: str, path: str, *, body: dict | None = None, query: dict[str, str] | None = None
) -> dict:
    url = f"{API}{path}"
    full_url = f"{url}?{urllib.parse.urlencode(query)}" if query else url
    headers = {"Authorization": _oauth1_header(method, url, query)}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode()[:800]
        except Exception:  # noqa: BLE001
            pass
        hint = ""
        if exc.code == 403 and "oauth1" in detail.lower():
            hint = (
                " — the app looks Read-only. Flip it to Read+Write in the X developer "
                "portal and regenerate the access token/secret."
            )
        raise XPostError(f"X API {exc.code}{hint}", status=exc.code, detail=detail) from exc
    except urllib.error.URLError as exc:
        raise XPostError(f"Network error contacting X: {exc.reason}") from exc


def whoami() -> dict:
    """Return the authenticated account (id, username, name) via GET /2/users/me."""
    return _request("GET", "/2/users/me").get("data", {})


def post_reply(tweet_id: str, text: str) -> str:
    """Post a reply to `tweet_id`. Returns the created tweet id."""
    body = {"text": text, "reply": {"in_reply_to_tweet_id": str(tweet_id)}}
    data = _request("POST", "/2/tweets", body=body).get("data", {})
    rid = data.get("id")
    if not rid:
        raise XPostError(f"No tweet id in response: {data}")
    return rid


def post_tweet(text: str) -> str:
    """Post a standalone tweet (no reply). Returns the created tweet id."""
    data = _request("POST", "/2/tweets", body={"text": text}).get("data", {})
    rid = data.get("id")
    if not rid:
        raise XPostError(f"No tweet id in response: {data}")
    return rid


def delete_tweet(tweet_id: str) -> bool:
    """Delete a tweet by id. Returns True if X reports it deleted."""
    data = _request("DELETE", f"/2/tweets/{tweet_id}").get("data", {})
    return bool(data.get("deleted"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--whoami", action="store_true", help="print the posting account and exit")
    ap.add_argument(
        "--self-test",
        action="store_true",
        help="post one throwaway tweet then delete it, to verify the write path",
    )
    args = ap.parse_args()

    lib.load_env()
    me = whoami()
    print(f"posting account: @{me.get('username')} ({me.get('name')}) id={me.get('id')}")
    if args.self_test:
        tid = post_tweet("testing, please ignore")
        print(f"posted test tweet id: {tid}")
        deleted = delete_tweet(tid)
        print(f"deleted: {deleted}")


if __name__ == "__main__":
    main()
