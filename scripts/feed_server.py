#!/usr/bin/env python3
"""Local X filtered-stream feed viewer.

Connects to the filtered stream (GET /2/tweets/search/stream) in a background
thread, buffers matching posts, and serves a Twitter-like web feed at
http://localhost:8888 with live updates over Server-Sent Events.

When SHIP_REPLIES=1, approved auto-reply decisions are posted back to X via
OAuth 1.0a (scripts/x_post.py), guarded by dedup, a daily cap, and a kill
switch. With SHIP_REPLIES=0 (default) it stays read-only and only logs what
it would post.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import sys
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
import os  # noqa: E402
import stream_lib as lib  # noqa: E402

# Load .env before any module-level flags are read so AUTO_DECIDE / SHIP_REPLIES
# and the like reflect the file (main() calls load_env again; it's idempotent).
try:
    lib.load_env()
except FileNotFoundError:
    pass

import decision_engine  # noqa: E402
import x_post  # noqa: E402

# Cache decisions per post id so we never re-spend tokens on the same post.
_decisions: dict[str, dict] = {}
_decisions_lock = threading.Lock()

# Auto-run the prompt on every in-scope post (no click needed). Toggle with AUTO_DECIDE=0.
AUTO_DECIDE = os.environ.get("AUTO_DECIDE", "1") not in ("0", "false", "False", "")
# Cap how many buffered (already-seen) posts get decided on startup, to bound token spend.
AUTO_BACKLOG = int(os.environ.get("AUTO_BACKLOG", "25"))
# LIFO so the freshest posts are decided first; backlog drains when idle.
_decision_queue: "queue.LifoQueue[str]" = queue.LifoQueue()
_queued: set[str] = set()
_queued_lock = threading.Lock()

FEED_FILE = lib.ROOT / "stream" / "feed.jsonl"
# Append-only decision log (survives restarts) — powers the report page.
DECISIONS_FILE = lib.ROOT / "stream" / "decisions.jsonl"
# Replies actually posted (written by scripts/post_reply.py and by auto-ship).
REPLIES_FILE = lib.ROOT / "stream" / "replies.jsonl"
MAX_BUFFER = 500

# --- Auto-ship replies to X ------------------------------------------------
# Master switch: when off, the worker logs what it WOULD post but never calls X.
SHIP_REPLIES = os.environ.get("SHIP_REPLIES", "0") not in ("0", "false", "False", "")
# Safety rail: stop posting once this many replies have shipped today (UTC).
SHIP_DAILY_CAP = int(os.environ.get("SHIP_DAILY_CAP", "30"))
# Dedup ledger: one JSON line per shipped reply (tweet_id, reply_id, text, ts, author).
SHIPPED_FILE = lib.ROOT / "stream" / "shipped.jsonl"
_shipped_ids: set[str] = set()  # tweet ids we've already replied to
_shipping: set[str] = set()  # tweet ids with a ship in flight right now
# Per-post ship outcome for the UI: pid -> {"status": ..., "reply_id"?, "url"?, "error"?}.
# status is one of "shipped" | "dry_run" | "failed" | "cap".
_ship_status: dict[str, dict] = {}
_ship_lock = threading.Lock()
HOST = "127.0.0.1"
PORT = 8888

# Posts that mention Boardy are out of scope for the stream-reply workflow
# (the separate mention-reply workflow owns those), so they never enter this feed.
BOARDY_HANDLE = "boardyai"

# How many accounts we're tracking (user rules synced to X). Cached so we don't
# re-read the large state file on every page load.
_tracked_cache = {"n": 0, "ts": 0.0}
_tracked_lock = threading.Lock()


def _tracked_count() -> int:
    now = time.time()
    with _tracked_lock:
        if _tracked_cache["n"] and now - _tracked_cache["ts"] < 60:
            return _tracked_cache["n"]
    try:
        n = int(lib.get_store_summary().get("synced_to_x", 0))
    except Exception:
        n = _tracked_cache["n"]
    with _tracked_lock:
        _tracked_cache["n"] = n
        _tracked_cache["ts"] = now
    return n


def _mentions_boardy(data: dict) -> bool:
    handle = BOARDY_HANDLE.lower()
    for m in (data.get("entities", {}) or {}).get("mentions", []) or []:
        if (m.get("username") or "").lower() == handle:
            return True
    return f"@{handle}" in (data.get("text", "") or "").lower()


def _post_out_of_scope(post: dict) -> bool:
    """Scope check on an already-normalized post (used for history + new posts)."""
    handle = BOARDY_HANDLE.lower()
    if (post.get("author", {}).get("username") or "").lower() == handle:
        return True  # Boardy's own post; not someone Boardy would reply to
    return f"@{handle}" in (post.get("text", "") or "").lower()

STREAM_PARAMS = {
    "tweet.fields": "created_at,public_metrics,lang,referenced_tweets,entities",
    "expansions": "author_id",
    "user.fields": "username,name,profile_image_url,verified",
}

_posts: deque[dict] = deque(maxlen=MAX_BUFFER)
_posts_lock = threading.Lock()
_subscribers: list[queue.Queue] = []
_subscribers_lock = threading.Lock()
_state = {"connected": False, "last_event": None, "received": 0, "error": None}


def _load_history() -> None:
    if not FEED_FILE.exists():
        return
    try:
        lines = FEED_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    kept: list[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            post = json.loads(line)
        except json.JSONDecodeError:
            continue
        if _post_out_of_scope(post):
            continue  # drop Boardy mentions / Boardy's own posts from history
        kept.append(line)
        _posts.append(post)
    # Keep only the most recent MAX_BUFFER in memory (the deque caps itself,
    # but the full history stays on disk so the report has cumulative totals).
    while len(_posts) > MAX_BUFFER:
        _posts.popleft()
    # Rewrite the file without out-of-scope posts so they never reload, but
    # retain ALL in-scope history (do not truncate to the in-memory buffer).
    if len(kept) != len(lines):
        try:
            FEED_FILE.write_text("\n".join(kept) + "\n", encoding="utf-8")
        except OSError:
            pass


def _persist(post: dict) -> None:
    FEED_FILE.parent.mkdir(parents=True, exist_ok=True)
    with FEED_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(post) + "\n")


def _persist_decision(post: dict, decision: dict) -> None:
    """Append a successful decision so the report survives restarts."""
    rec = dict(decision)
    rec["id"] = str(post.get("id") or "")
    rec["author"] = (post.get("author") or {}).get("username")
    rec["kind"] = post.get("kind")
    rec["url"] = post.get("url")
    rec["decided_at"] = time.time()
    DECISIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with DECISIONS_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _load_decisions() -> None:
    """Seed the in-memory decision cache from the persisted log."""
    if not DECISIONS_FILE.exists():
        return
    try:
        lines = DECISIONS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        pid = str(rec.get("id") or "")
        if not pid or not rec.get("action"):
            continue
        _decisions[pid] = {
            k: rec[k]
            for k in ("action", "reasoning", "replyText", "dmPrefillText", "category", "tools_used")
            if k in rec
        }


def _load_shipped() -> None:
    """Seed the in-memory dedup set from the persisted ship ledger."""
    if not SHIPPED_FILE.exists():
        return
    try:
        lines = SHIPPED_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        tid = str(rec.get("tweet_id") or "")
        if tid:
            _shipped_ids.add(tid)
            rid = str(rec.get("reply_id") or "")
            status = {"status": "shipped"}
            if rid:
                status["reply_id"] = rid
                status["url"] = f"https://x.com/i/status/{rid}"
            _ship_status[tid] = status


def _shipped_today_count() -> int:
    """Count ledger entries shipped today (UTC) for the daily cap."""
    if not SHIPPED_FILE.exists():
        return 0
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        lines = SHIPPED_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    n = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            day = datetime.fromtimestamp(float(rec.get("ts")), tz=timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if day == today:
            n += 1
    return n


def _append_shipped(rec: dict) -> None:
    SHIPPED_FILE.parent.mkdir(parents=True, exist_ok=True)
    with SHIPPED_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    # Mirror into replies.jsonl so the report's "actually replied" totals include
    # auto-shipped replies (same in_reply_to key post_reply.py uses).
    REPLIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with REPLIES_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "in_reply_to": rec.get("tweet_id"),
            "reply_id": rec.get("reply_id"),
            "text": rec.get("text"),
            "account": rec.get("account"),
            "posted_at": datetime.now(timezone.utc).isoformat(),
            "source": "auto-ship",
        }) + "\n")


def _ship_reply(post: dict, decision: dict) -> None:
    """Post an approved reply to X, guarded by dedup, daily cap, and kill switch."""
    pid = str(post.get("id") or "")
    text = (decision.get("replyText") or "").strip()
    author = (post.get("author") or {}).get("username")
    if not pid or not text:
        return

    with _ship_lock:
        if pid in _shipped_ids or pid in _shipping:
            return
        if not SHIP_REPLIES:
            _ship_status[pid] = {"status": "dry_run"}
            outcome = "dry_run"
        else:
            today = _shipped_today_count()
            if today >= SHIP_DAILY_CAP:
                _ship_status[pid] = {"status": "cap"}
                outcome = "cap"
            else:
                _shipping.add(pid)
                outcome = "ship"

    if outcome == "dry_run":
        print(f"[ship] DRY-RUN (SHIP_REPLIES=0) would reply to {pid} "
              f"(@{author}): {text[:80]!r}", flush=True)
        _publish("ship_status", {"id": pid, "status": "dry_run"})
        return
    if outcome == "cap":
        print(f"[ship] daily cap hit ({SHIP_DAILY_CAP}); "
              f"skipping {pid} (@{author})", flush=True)
        _publish("ship_status", {"id": pid, "status": "cap"})
        return

    try:
        reply_id = x_post.post_reply(pid, text)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        with _ship_lock:
            _shipping.discard(pid)
            _ship_status[pid] = {"status": "failed", "error": err}
        print(f"[ship] FAILED {pid} (@{author}): {err}", flush=True)
        _publish("ship_status", {"id": pid, "status": "failed", "error": err})
        return

    url = f"https://x.com/i/status/{reply_id}"
    with _ship_lock:
        _shipping.discard(pid)
        _shipped_ids.add(pid)
        _ship_status[pid] = {"status": "shipped", "reply_id": reply_id, "url": url}
    rec = {
        "tweet_id": pid,
        "reply_id": reply_id,
        "text": text,
        "ts": time.time(),
        "author": author,
    }
    _append_shipped(rec)
    print(f"[ship] shipped ✓ reply {reply_id} → {pid} (@{author}) {url}", flush=True)
    _publish("ship_status", {"id": pid, "status": "shipped", "reply_id": reply_id,
                             "url": url, "text": text, "author": author})


def _publish(kind: str, payload: dict) -> None:
    env = {"kind": kind, "payload": payload}
    with _subscribers_lock:
        dead = []
        for q in _subscribers:
            try:
                q.put_nowait(env)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _subscribers.remove(q)


def _broadcast(post: dict) -> None:
    _publish("post", post)


def _broadcast_decision(post_id: str, decision: dict) -> None:
    _publish("decision", {"id": post_id, "decision": decision})


def _enqueue_decision(post: dict) -> None:
    if not AUTO_DECIDE:
        return
    # Original posts, quote tweets, and replies are in scope for auto-decide;
    # reposts (retweets) are skipped without evaluation (see decision_engine).
    # Don't enqueue reposts to avoid queue churn — they still show in the feed.
    if post.get("kind") not in ("post", "quote", "reply"):
        return
    pid = str(post.get("id") or "")
    if not pid:
        return
    with _decisions_lock:
        if pid in _decisions:
            return
    with _queued_lock:
        if pid in _queued:
            return
        _queued.add(pid)
    _decision_queue.put(pid)


def _decision_worker() -> None:
    """Serialized worker: runs the prompt on queued posts, broadcasts each result."""
    while True:
        pid = _decision_queue.get()
        try:
            with _decisions_lock:
                if pid in _decisions:
                    continue
            with _posts_lock:
                post = next((p for p in _posts if str(p.get("id")) == pid), None)
            if post is None:
                continue
            try:
                result = decision_engine.decide(post)
            except Exception as exc:  # noqa: BLE001
                result = {"error": f"{type(exc).__name__}: {exc}"}
            if "error" not in result:
                with _decisions_lock:
                    _decisions[pid] = result
                _persist_decision(post, result)
            _broadcast_decision(pid, result)
            verdict = result.get("action") or result.get("error", "?")
            print(f"[decide] {pid} -> {verdict}", flush=True)
            if result.get("action") == "reply":
                _ship_reply(post, result)
        finally:
            with _queued_lock:
                _queued.discard(pid)
            _decision_queue.task_done()


def _normalize(event: dict) -> dict | None:
    data = event.get("data")
    if not data:
        return None
    if _mentions_boardy(data):
        return None  # out of scope: handled by the mention-reply workflow
    users = {u["id"]: u for u in event.get("includes", {}).get("users", [])}
    author = users.get(data.get("author_id", ""), {})
    username = author.get("username", "unknown")
    if username.lower() == BOARDY_HANDLE:
        return None  # Boardy's own post; not a reply target
    refs = data.get("referenced_tweets", []) or []
    kind = "post"
    for r in refs:
        if r.get("type") == "retweeted":
            kind = "repost"
        elif r.get("type") == "replied_to" and kind == "post":
            kind = "reply"
        elif r.get("type") == "quoted" and kind == "post":
            kind = "quote"
    metrics = data.get("public_metrics", {}) or {}
    return {
        "id": data.get("id"),
        "text": data.get("text", ""),
        "created_at": data.get("created_at"),
        "lang": data.get("lang"),
        "kind": kind,
        "author": {
            "username": username,
            "name": author.get("name", username),
            "avatar": (author.get("profile_image_url") or "").replace("_normal", "_bigger"),
            "verified": author.get("verified", False),
        },
        "metrics": {
            "reply": metrics.get("reply_count", 0),
            "repost": metrics.get("retweet_count", 0),
            "like": metrics.get("like_count", 0),
            "quote": metrics.get("quote_count", 0),
            "impression": metrics.get("impression_count", 0),
        },
        "matched_rules": [
            r.get("tag", r.get("id", "")) for r in event.get("matching_rules", [])
        ],
        "url": f"https://x.com/{username}/status/{data.get('id')}",
        "received_at": time.time(),
    }


def _stream_loop() -> None:
    """Connect to the filtered stream, reconnecting with backoff."""
    params = urllib.parse.urlencode(STREAM_PARAMS)
    url = f"{lib.STREAM_URL}?{params}"
    backoff = 1
    while True:
        try:
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {lib.bearer()}"}, method="GET"
            )
            with urllib.request.urlopen(req, timeout=90) as resp:
                _state["connected"] = True
                _state["error"] = None
                backoff = 1
                print(f"[feed] connected to filtered stream", flush=True)
                buffer = b""
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    buffer += chunk
                    while b"\r\n" in buffer:
                        line, buffer = buffer.split(b"\r\n", 1)
                        line = line.strip()
                        if not line:
                            continue  # keep-alive heartbeat
                        try:
                            event = json.loads(line.decode())
                        except json.JSONDecodeError:
                            continue
                        post = _normalize(event)
                        if not post:
                            continue
                        with _posts_lock:
                            _posts.append(post)
                        _state["received"] += 1
                        _state["last_event"] = time.time()
                        _persist(post)
                        _broadcast(post)
                        _enqueue_decision(post)
                        print(
                            f"[feed] @{post['author']['username']}: "
                            f"{post['text'][:80]!r}",
                            flush=True,
                        )
        except urllib.error.HTTPError as exc:
            _state["connected"] = False
            detail = ""
            try:
                detail = exc.read().decode()[:200]
            except Exception:
                pass
            _state["error"] = f"HTTP {exc.code}: {detail}"
            wait = 60 if exc.code == 429 else min(backoff * 2, 60)
            print(f"[feed] {exc.code} error, reconnecting in {wait}s: {detail}", flush=True)
            time.sleep(wait)
            backoff = min(backoff * 2, 30)
        except Exception as exc:  # noqa: BLE001
            _state["connected"] = False
            _state["error"] = str(exc)
            wait = min(backoff * 2, 30)
            print(f"[feed] stream dropped ({exc}); reconnecting in {wait}s", flush=True)
            time.sleep(wait)
            backoff = min(backoff * 2, 30)


INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Stream · the network, live</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,400;9..144,500;9..144,600&family=Inter:wght@400;450;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --paper:    #f3ede2;   /* warm cream ground */
    --paper-2:  #faf6ee;   /* lighter wash for hover */
    --ink:      #2c2620;   /* espresso */
    --ink-soft: #5b5249;   /* muted body */
    --muted:    #998d7c;   /* warm taupe */
    --line:     #e2d8c7;   /* hairline */
    --line-2:   #ece3d5;
    --clay:     #b3623f;   /* terracotta accent */
    --sage:     #7c8466;   /* olive accent */
    --clay-soft: rgba(179,98,63,.10);
    --sage-soft: rgba(124,132,102,.14);
    --serif: "Fraunces", Georgia, "Times New Roman", serif;
    --sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  html { -webkit-font-smoothing: antialiased; text-rendering: optimizeLegibility; }
  body {
    margin: 0; color: var(--ink); font-family: var(--sans);
    background:
      radial-gradient(1200px 600px at 80% -10%, rgba(179,98,63,.05), transparent 60%),
      radial-gradient(900px 500px at -10% 110%, rgba(124,132,102,.06), transparent 55%),
      var(--paper);
    background-attachment: fixed;
  }
  ::selection { background: var(--clay-soft); }
  .app { max-width: 640px; margin: 0 auto; padding: 0 22px 80px; }

  header {
    position: sticky; top: 0; z-index: 20;
    backdrop-filter: blur(10px) saturate(1.1);
    background: linear-gradient(to bottom, rgba(243,237,226,.92), rgba(243,237,226,.72));
    margin: 0 -22px; padding: 22px 22px 16px;
    border-bottom: 1px solid var(--line);
  }
  .masthead { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; }
  .wordmark { font-family: var(--serif); font-weight: 500; font-size: 30px; letter-spacing: -0.5px; line-height: 1; }
  .wordmark em { font-style: italic; color: var(--clay); }
  .tagline { font-size: 12.5px; color: var(--muted); margin-top: 7px; letter-spacing: .02em; }
  .status { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--ink-soft);
            text-transform: lowercase; letter-spacing: .03em; white-space: nowrap; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--muted); }
  .dot.live { background: var(--sage); box-shadow: 0 0 0 0 rgba(124,132,102,.5); animation: pulse 2.4s infinite; }
  @keyframes pulse { 0%{box-shadow:0 0 0 0 rgba(124,132,102,.45)} 70%{box-shadow:0 0 0 7px rgba(124,132,102,0)} 100%{box-shadow:0 0 0 0 rgba(124,132,102,0)} }

  .meta { font-size: 12px; color: var(--muted); padding: 16px 2px 4px; letter-spacing: .04em;
          text-transform: uppercase; }

  .post {
    display: grid; grid-template-columns: 46px 1fr; gap: 16px;
    padding: 22px 6px; border-bottom: 1px solid var(--line);
    text-decoration: none; color: inherit; cursor: pointer;
    transition: background .25s ease, padding .2s ease; animation: fadein .5s cubic-bezier(.2,.7,.2,1);
    position: relative;
  }
  .post:hover { background: var(--paper-2); border-radius: 14px; }
  @keyframes fadein { from { opacity: 0; transform: translateY(-7px);} to {opacity:1; transform:none;} }
  .post.new::before {
    content: ""; position: absolute; left: -2px; top: 22px; bottom: 22px; width: 2px;
    background: var(--clay); border-radius: 2px;
  }
  .post.new { background: var(--clay-soft); border-radius: 14px; }

  .avatar { width: 46px; height: 46px; border-radius: 50%; object-fit: cover;
            background: var(--line-2); box-shadow: 0 0 0 1px var(--line) inset; }
  .body { min-width: 0; }
  .row1 { display: flex; align-items: baseline; gap: 7px; flex-wrap: wrap; }
  .name { font-family: var(--serif); font-weight: 500; font-size: 17px; letter-spacing: -0.2px; color: var(--ink); }
  .verified { color: var(--sage); font-size: 12px; transform: translateY(-1px); }
  .handle { color: var(--muted); font-size: 13.5px; }
  .time { color: var(--muted); font-size: 13.5px; }
  .time::before { content: "·"; margin-right: 6px; }
  .kind { margin-left: auto; align-self: center; font-size: 9.5px; color: var(--clay);
          letter-spacing: .14em; text-transform: uppercase; font-weight: 600; }

  .text { margin: 9px 0 12px; font-size: 15.5px; line-height: 1.62; color: var(--ink-soft);
          white-space: pre-wrap; word-wrap: break-word; }

  .rules { margin: 0 0 12px; display: flex; flex-wrap: wrap; gap: 6px; }
  .tag { font-size: 10.5px; color: var(--sage); background: var(--sage-soft);
         border-radius: 999px; padding: 3px 10px; letter-spacing: .02em; }

  .metrics { display: flex; gap: 20px; color: var(--muted); font-size: 12.5px; letter-spacing: .01em; }
  .metrics b { color: var(--ink); font-weight: 600; font-variant-numeric: tabular-nums; }

  .decision-bar { margin-top: 14px; }
  .ask-btn {
    font-family: var(--sans); font-size: 11px; letter-spacing: .1em; text-transform: uppercase;
    font-weight: 600; color: var(--clay); background: transparent; border: 1px solid var(--line);
    border-radius: 999px; padding: 6px 14px; cursor: pointer; transition: all .2s ease;
  }
  .ask-btn:hover { background: var(--clay-soft); border-color: var(--clay); }
  .ask-btn:disabled { opacity: .55; cursor: default; }
  .decision {
    margin-top: 12px; border: 1px solid var(--line); border-radius: 13px; overflow: hidden;
    animation: fadein .4s ease; background: rgba(255,255,255,.4);
  }
  .decision .head {
    display: flex; align-items: center; gap: 9px; padding: 11px 14px; border-bottom: 1px solid var(--line-2);
    font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase; font-weight: 600;
  }
  .decision .head.reply { background: var(--sage-soft); color: var(--sage); }
  .decision .head.skip  { background: rgba(153,141,124,.12); color: var(--muted); }
  .decision .head.error { background: var(--clay-soft); color: var(--clay); }
  .decision .head .cat { margin-left: auto; opacity: .7; letter-spacing: .06em; }
  .decision .reply-text {
    font-family: var(--serif); font-size: 16px; line-height: 1.5; color: var(--ink);
    padding: 14px; white-space: pre-wrap;
  }
  .decision .meta-row { padding: 0 14px 13px; font-size: 12px; color: var(--ink-soft); line-height: 1.55; }
  .decision .meta-row .lbl { color: var(--muted); text-transform: uppercase; letter-spacing: .08em; font-size: 9.5px; display: block; margin: 9px 0 3px; }
  .decision .dm { font-style: italic; color: var(--ink-soft); }
  .decision .tools { font-family: var(--sans); font-size: 11px; color: var(--muted); }

  .decision .ship-row {
    display: flex; align-items: center; flex-wrap: wrap; gap: 8px 10px;
    padding: 11px 14px; border-top: 1px solid var(--line-2);
  }
  .ship { font-size: 10px; letter-spacing: .12em; text-transform: uppercase; font-weight: 600;
          border-radius: 999px; padding: 3px 10px; white-space: nowrap; }
  .ship-ok   { color: #fff; background: var(--sage); }
  .ship-dry  { color: var(--ink-soft); background: rgba(153,141,124,.14); }
  .ship-fail { color: #fff; background: var(--clay); }
  .ship-cap  { color: var(--clay); background: var(--clay-soft); }
  .ship-none { color: var(--muted); background: transparent; border: 1px dashed var(--line); }
  .ship-link { font-size: 11px; color: var(--clay); text-decoration: none; font-weight: 600; letter-spacing: .02em; }
  .ship-link:hover { text-decoration: underline; }
  .ship-err { font-size: 11px; color: var(--ink-soft); font-family: var(--sans); flex-basis: 100%; line-height: 1.45; }

  .empty { padding: 90px 24px; text-align: center; color: var(--muted); }
  .empty .glyph { font-family: var(--serif); font-style: italic; font-size: 40px; color: var(--clay); opacity: .7; }
  .empty h2 { font-family: var(--serif); font-weight: 500; color: var(--ink); font-size: 19px; margin: 14px 0 6px; }
  .empty p { font-size: 13.5px; max-width: 320px; margin: 0 auto; line-height: 1.6; }
</style>
</head>
<body>
  <div class="app">
    <header>
      <div class="masthead">
        <div>
          <div class="wordmark">the <em>stream</em></div>
          <div class="tagline">posts from the people Boardy follows, as they happen</div>
          <div class="tagline" style="margin-top:5px;">tracking <b id="tracking" style="color:var(--clay);font-size:15px;">&mdash;</b> accounts</div>
        </div>
        <div class="status">
          <a href="/report" style="color:var(--clay);text-decoration:none;font-weight:600;letter-spacing:.06em;">report &#8594;</a>
          <span class="dot" id="dot"></span><span id="statusText">connecting</span>
        </div>
      </div>
    </header>
    <div class="meta" id="meta">loading</div>
    <div id="feed">
      <div class="empty" id="empty">
        <div class="glyph">&#8212;</div>
        <h2>Nothing yet</h2>
        <p>Posts from your tracked users will surface here the moment they appear.</p>
      </div>
    </div>
  </div>
<script>
  const feed = document.getElementById('feed');
  const empty = document.getElementById('empty');
  const dot = document.getElementById('dot');
  const statusText = document.getElementById('statusText');
  const meta = document.getElementById('meta');
  let count = 0;
  let AUTO = true;                 // server drives this; updated from /api/posts
  const panels = {};               // post id -> decision panel element
  const buttons = {};              // post id -> ask button element
  const shipStatus = {};           // post id -> {status, reply_id, url, error}

  function esc(s){ return (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
  function rel(ts){
    if(!ts) return '';
    const d = new Date(ts);
    const s = Math.floor((Date.now()-d.getTime())/1000);
    if(s<60) return s+'s ago';
    if(s<3600) return Math.floor(s/60)+'m ago';
    if(s<86400) return Math.floor(s/3600)+'h ago';
    return d.toLocaleDateString(undefined,{month:'short',day:'numeric'});
  }
  function fmt(n){ return n>=1000 ? (n/1000).toFixed(1).replace(/\\.0$/,'')+'k' : (n||0); }

  function render(p, isNew){
    const el = document.createElement('a');
    el.className = 'post' + (isNew ? ' new' : '');
    el.href = p.url; el.target = '_blank'; el.rel = 'noopener';
    const av = p.author.avatar || 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="46" height="46"><rect width="46" height="46" fill="%23ece3d5"/></svg>';
    const tags = (p.matched_rules||[]).map(t => '<span class="tag">'+esc(t)+'</span>').join('');
    el.innerHTML = `
      <img class="avatar" src="${esc(av)}" loading="lazy" onerror="this.style.visibility='hidden'"/>
      <div class="body">
        <div class="row1">
          <span class="name">${esc(p.author.name)}</span>
          ${p.author.verified ? '<span class="verified">&#10003;</span>' : ''}
          <span class="handle">@${esc(p.author.username)}</span>
          <span class="time">${rel(p.created_at)}</span>
          <span class="kind">${esc(p.kind)}</span>
        </div>
        <div class="text">${esc(p.text)}</div>
        <div class="rules">${tags}</div>
        <div class="metrics">
          <span><b>${fmt(p.metrics.reply)}</b> replies</span>
          <span><b>${fmt(p.metrics.repost)}</b> reposts</span>
          <span><b>${fmt(p.metrics.like)}</b> likes</span>
          <span><b>${fmt(p.metrics.impression)}</b> views</span>
        </div>
        <div class="decision-bar">
          <button class="ask-btn" data-id="${esc(p.id||'')}">ask Boardy</button>
          <div class="decision" hidden></div>
        </div>
      </div>`;
    const panel = el.querySelector('.decision');
    const btn = el.querySelector('.ask-btn');
    if(p.id){
      panels[p.id] = panel; buttons[p.id] = btn; panel.dataset.pid = p.id;
      // Only freshly-streamed posts are auto-queued server-side; show pending for those.
      if(AUTO && isNew){ btn.disabled = true; btn.textContent = 'deciding…'; }
    }
    if(isNew){ setTimeout(()=>el.classList.remove('new'), 3000); }
    return el;
  }

  function applyDecision(id, d){
    const panel = panels[id]; if(panel) renderDecision(panel, d);
    const btn = buttons[id];
    if(btn){
      if(d && d.error){ btn.disabled = false; btn.textContent = 'retry'; }
      else { btn.disabled = true; btn.textContent = 'ran ✓'; }
    }
  }

  function shipHtml(s){
    if(!s || !s.status) return '<span class="ship ship-none">not shipped</span>';
    if(s.status === 'shipped'){
      const link = s.url ? '<a class="ship-link" href="'+esc(s.url)+'" target="_blank" rel="noopener">view reply &#8599;</a>' : '';
      return '<span class="ship ship-ok">shipped &#10003;</span>' + link;
    }
    if(s.status === 'dry_run') return '<span class="ship ship-dry">not shipped &middot; dry run</span>';
    if(s.status === 'failed')  return '<span class="ship ship-fail">ship failed</span>'
      + (s.error ? '<span class="ship-err">'+esc(s.error)+'</span>' : '');
    if(s.status === 'cap')     return '<span class="ship ship-cap">cap reached</span>';
    return '<span class="ship ship-none">not shipped</span>';
  }

  function applyShipStatus(id, s){
    if(!id) return;
    shipStatus[id] = s;
    const panel = panels[id];
    if(!panel) return;
    const row = panel.querySelector('[data-ship]');
    if(row) row.innerHTML = shipHtml(s);
  }

  function renderDecision(panel, d){
    panel.hidden = false;
    if(d.error){
      panel.innerHTML = '<div class="head error">preview unavailable</div>'
        + '<div class="meta-row">' + esc(d.error) + '</div>';
      return;
    }
    const tools = (d.tools_used && d.tools_used.length)
      ? '<span class="lbl">tools used</span><span class="tools">' + esc(d.tools_used.join(' · ')) + '</span>' : '';
    if(d.action === 'reply'){
      const pid = panel.dataset.pid || '';
      const dm = d.dmPrefillText
        ? '<span class="lbl">dm prefill</span><span class="dm">' + esc(d.dmPrefillText) + '</span>' : '';
      panel.innerHTML =
        '<div class="head reply">would reply<span class="cat">' + esc(d.category||'') + '</span></div>'
        + '<div class="reply-text">' + esc(d.replyText||'') + '</div>'
        + '<div class="meta-row">'
        +   '<span class="lbl">why</span>' + esc(d.reasoning||'')
        +   dm + tools
        + '</div>'
        + '<div class="ship-row" data-ship>' + shipHtml(shipStatus[pid]) + '</div>';
    } else {
      panel.innerHTML =
        '<div class="head skip">would skip</div>'
        + '<div class="meta-row"><span class="lbl">why</span>' + esc(d.reasoning||'') + tools + '</div>';
    }
  }

  feed.addEventListener('click', e => {
    const btn = e.target.closest('.ask-btn');
    if(!btn) return;
    e.preventDefault(); e.stopPropagation();
    const panel = btn.parentElement.querySelector('.decision');
    btn.disabled = true; const label = btn.textContent; btn.textContent = 'thinking…';
    fetch('/api/decide', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({id: btn.dataset.id})})
      .then(r=>r.json())
      .then(d=>{ renderDecision(panel, d); btn.textContent = 'ran ✓'; })
      .catch(err=>{ renderDecision(panel, {error:String(err)}); btn.disabled=false; btn.textContent=label; });
  });

  function prepend(p, isNew){
    if(empty) empty.style.display = 'none';
    feed.insertBefore(render(p, isNew), feed.firstChild);
    count++;
    updateMeta();
  }
  function updateMeta(){ meta.textContent = count + (count===1?' post':' posts') + ' gathered'; }

  fetch('/api/posts').then(r=>r.json()).then(d=>{
    if(typeof d.auto === 'boolean') AUTO = d.auto;
    if(typeof d.tracking === 'number'){ document.getElementById('tracking').textContent = d.tracking.toLocaleString(); }
    (d.posts||[]).forEach(p => { feed.appendChild(render(p, false)); count++; });
    if(count>0 && empty) empty.style.display='none';
    Object.assign(shipStatus, d.ship_status||{});
    Object.entries(d.decisions||{}).forEach(([id, dec]) => applyDecision(id, dec));
    Object.entries(d.ship_status||{}).forEach(([id, s]) => applyShipStatus(id, s));
    updateMeta();
  });

  const ev = new EventSource('/events');
  ev.onopen = () => { dot.classList.add('live'); statusText.textContent = 'live'; };
  ev.onerror = () => { dot.classList.remove('live'); statusText.textContent = 'reconnecting'; };
  ev.addEventListener('post', e => { prepend(JSON.parse(e.data), true); });
  ev.addEventListener('decision', e => { const m = JSON.parse(e.data); applyDecision(m.id, m.decision); });
  ev.addEventListener('ship_status', e => { const m = JSON.parse(e.data); applyShipStatus(m.id, m); });
  ev.addEventListener('status', e => {
    const s = JSON.parse(e.data);
    if(s.connected){ dot.classList.add('live'); statusText.textContent = 'live'; }
    else { dot.classList.remove('live'); statusText.textContent = s.error ? 'error' : 'offline'; }
  });
</script>
</body>
</html>"""


REPORT_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Stream · report</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,400;9..144,500;9..144,600&family=Inter:wght@400;450;500;600&display=swap" rel="stylesheet">
<style>
  :root {
    --paper:#f3ede2; --paper-2:#faf6ee; --ink:#2c2620; --ink-soft:#5b5249;
    --muted:#998d7c; --line:#e2d8c7; --line-2:#ece3d5; --clay:#b3623f; --sage:#7c8466;
    --clay-soft:rgba(179,98,63,.10); --sage-soft:rgba(124,132,102,.14);
    --serif:"Fraunces",Georgia,serif; --sans:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;
  }
  * { box-sizing:border-box; }
  html { -webkit-font-smoothing:antialiased; text-rendering:optimizeLegibility; }
  body {
    margin:0; color:var(--ink); font-family:var(--sans);
    background:
      radial-gradient(1200px 600px at 80% -10%, rgba(179,98,63,.05), transparent 60%),
      radial-gradient(900px 500px at -10% 110%, rgba(124,132,102,.06), transparent 55%),
      var(--paper);
    background-attachment:fixed;
  }
  .app { max-width:920px; margin:0 auto; padding:0 22px 90px; }
  header {
    position:sticky; top:0; z-index:20; backdrop-filter:blur(10px) saturate(1.1);
    background:linear-gradient(to bottom, rgba(243,237,226,.92), rgba(243,237,226,.72));
    margin:0 -22px; padding:22px 22px 16px; border-bottom:1px solid var(--line);
  }
  .masthead { display:flex; align-items:flex-end; justify-content:space-between; gap:16px; }
  .wordmark { font-family:var(--serif); font-weight:500; font-size:30px; letter-spacing:-.5px; line-height:1; }
  .wordmark em { font-style:italic; color:var(--clay); }
  .tagline { font-size:12.5px; color:var(--muted); margin-top:7px; letter-spacing:.02em; }
  .backlink { font-size:12.5px; color:var(--clay); text-decoration:none; font-weight:600; letter-spacing:.06em; white-space:nowrap; }

  .section-label { font-size:11px; color:var(--muted); letter-spacing:.14em; text-transform:uppercase;
                   font-weight:600; margin:30px 2px 12px; }

  .cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; }
  .card { background:rgba(255,255,255,.45); border:1px solid var(--line); border-radius:15px; padding:16px 16px 14px; }
  .card .num { font-family:var(--serif); font-weight:500; font-size:32px; letter-spacing:-.5px; color:var(--ink);
               font-variant-numeric:tabular-nums; line-height:1; }
  .card .lbl { font-size:11px; color:var(--muted); letter-spacing:.06em; text-transform:uppercase; margin-top:9px; }
  .card.accent .num { color:var(--clay); }
  .card.sage .num { color:var(--sage); }

  .bars { background:rgba(255,255,255,.4); border:1px solid var(--line); border-radius:15px; padding:16px 18px; }
  .bar-row { display:grid; grid-template-columns:120px 1fr 52px; align-items:center; gap:12px; padding:7px 0; }
  .bar-row .k { font-size:13px; color:var(--ink-soft); text-transform:capitalize; }
  .bar-track { background:var(--line-2); border-radius:999px; height:10px; overflow:hidden; }
  .bar-fill { display:block; height:100%; min-width:6px; background:var(--sage); border-radius:999px; }
  .bar-row .v { font-size:12.5px; color:var(--ink); text-align:right; font-variant-numeric:tabular-nums; }

  .controls { display:flex; gap:8px; align-items:center; margin:0 2px 10px; }
  .controls .hint { font-size:12px; color:var(--muted); margin-right:auto; }
  .sortbtn { font-family:var(--sans); font-size:11px; letter-spacing:.07em; text-transform:uppercase; font-weight:600;
             color:var(--ink-soft); background:transparent; border:1px solid var(--line); border-radius:999px;
             padding:6px 13px; cursor:pointer; transition:all .18s ease; }
  .sortbtn:hover { background:var(--paper-2); }
  .sortbtn.active { color:var(--clay); border-color:var(--clay); background:var(--clay-soft); }

  .table { background:rgba(255,255,255,.4); border:1px solid var(--line); border-radius:15px; overflow:hidden; }
  .thead, .arow { display:grid; grid-template-columns:34px 1fr 88px 92px 84px 30px; align-items:center; gap:8px; }
  .thead { padding:12px 16px; border-bottom:1px solid var(--line-2); font-size:9.5px; letter-spacing:.1em;
           text-transform:uppercase; color:var(--muted); font-weight:600; }
  .thead .r, .arow .r { text-align:right; }
  .acct { border-bottom:1px solid var(--line-2); }
  .acct:last-child { border-bottom:none; }
  .arow { padding:13px 16px; cursor:pointer; transition:background .18s ease; }
  .arow:hover { background:var(--paper-2); }
  .rank { color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }
  .who { min-width:0; }
  .who .nm { font-family:var(--serif); font-size:15px; color:var(--ink); font-weight:500; white-space:nowrap;
             overflow:hidden; text-overflow:ellipsis; }
  .who .hd { font-size:12px; color:var(--muted); }
  .num-cell { text-align:right; font-variant-numeric:tabular-nums; font-size:14px; color:var(--ink); }
  .num-cell.dim { color:var(--muted); }
  .num-cell b { color:var(--clay); }
  .chev { color:var(--muted); text-align:center; transition:transform .2s ease; }
  .acct.open .chev { transform:rotate(90deg); color:var(--clay); }

  .drawer { display:none; padding:2px 16px 14px 56px; }
  .acct.open .drawer { display:block; }
  .prow { display:flex; align-items:center; gap:10px; padding:8px 0; border-top:1px dashed var(--line-2); text-decoration:none; }
  .prow:first-child { border-top:none; }
  .prow .ptxt { flex:1; min-width:0; font-size:13px; color:var(--ink-soft); white-space:nowrap; overflow:hidden;
                text-overflow:ellipsis; }
  .prow:hover .ptxt { color:var(--ink); }
  .badge { font-size:9px; letter-spacing:.08em; text-transform:uppercase; font-weight:600; border-radius:999px;
           padding:2px 8px; white-space:nowrap; }
  .b-kind { color:var(--muted); background:var(--line-2); }
  .b-reply { color:var(--sage); background:var(--sage-soft); }
  .b-skip { color:var(--muted); background:rgba(153,141,124,.12); }
  .b-replied { color:#fff; background:var(--clay); }
  .b-none { color:var(--muted); background:transparent; border:1px dashed var(--line); }

  .note { font-size:12px; color:var(--muted); margin:14px 2px 0; line-height:1.5; }
  .loading { padding:60px; text-align:center; color:var(--muted); }

  .filterbar { display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin:22px 0 4px;
               background:rgba(255,255,255,.4); border:1px solid var(--line); border-radius:14px; padding:12px 14px; }
  .filterbar .flabel { font-size:10px; letter-spacing:.12em; text-transform:uppercase; color:var(--muted);
                       font-weight:600; margin-right:2px; }
  .filterbar input[type=date] { font-family:var(--sans); font-size:12.5px; color:var(--ink); background:var(--paper-2);
                       border:1px solid var(--line); border-radius:9px; padding:5px 9px; }
  .filterbar .fdash { color:var(--muted); font-size:12px; }
  .filterbar .spacer { flex:1; }
  .filterbar .rangehint { font-size:11px; color:var(--muted); letter-spacing:.02em; }
</style>
</head>
<body>
  <div class="app">
    <header>
      <div class="masthead">
        <div>
          <div class="wordmark">the <em>stream</em> · report</div>
          <div class="tagline">what came in, what Boardy decided, what Boardy posted</div>
          <div class="tagline" style="margin-top:5px;">tracking <b id="tracking" style="color:var(--clay);font-size:15px;">&mdash;</b> accounts</div>
        </div>
        <a class="backlink" href="/">&#8592; live feed</a>
      </div>
    </header>

    <div id="root"><div class="loading">loading report&hellip;</div></div>
  </div>

<script>
  let DATA = null;
  let SORT = "total";
  let START = "";
  let END = "";

  function ymd(d){ return d.toISOString().slice(0,10); }
  function load(){
    const q = [];
    if(START) q.push('start='+START);
    if(END) q.push('end='+END);
    fetch('/api/report'+(q.length?'?'+q.join('&'):''))
      .then(r=>r.json()).then(d=>{ DATA=d; render(); })
      .catch(e=>{ document.getElementById('root').innerHTML = '<div class="loading">failed to load: '+esc(String(e))+'</div>'; });
  }
  function setPreset(p){
    if(p==='all'){ START=''; END=''; }
    else if(p==='today'){ const t=ymd(new Date()); START=t; END=t; }
    else { const n=parseInt(p,10); START=ymd(new Date(Date.now()-(n-1)*86400000)); END=ymd(new Date()); }
    load();
  }

  function esc(s){ return (s||'').replace(/[&<>\"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;'}[c])); }
  function fmt(n){ return (n||0).toLocaleString(); }

  function card(num, lbl, cls){
    return '<div class="card '+(cls||'')+'"><div class="num">'+fmt(num)+'</div><div class="lbl">'+lbl+'</div></div>';
  }

  function renderCards(t){
    const rate = t.decided_reply ? Math.round(100*t.replied_actual/t.decided_reply) : 0;
    return '<div class="cards">'
      + card(t.total_posts, 'total posts in stream')
      + card(t.decided_total, 'posts decided')
      + card(t.decided_reply, 'decided to reply', 'sage')
      + card(t.replied_actual, 'actually replied', 'accent')
      + card(t.decided_skip, 'decided not to reply')
      + '</div>';
  }

  function renderKinds(kinds){
    const entries = Object.entries(kinds).sort((a,b)=>b[1]-a[1]);
    const max = entries.length ? entries[0][1] : 1;
    if(!entries.length) return '<div class="bars"><div class="bar-row"><span class="k">no posts yet</span></div></div>';
    let rows = entries.map(([k,v]) => {
      const pct = Math.max(3, Math.round(100*v/max));
      return '<div class="bar-row"><span class="k">'+esc(k)+'</span>'
        + '<span class="bar-track"><span class="bar-fill" style="width:'+pct+'%"></span></span>'
        + '<span class="v">'+fmt(v)+'</span></div>';
    }).join('');
    return '<div class="bars">'+rows+'</div>';
  }

  function decisionBadge(d){
    if(d==='reply') return '<span class="badge b-reply">reply</span>';
    if(d==='skip')  return '<span class="badge b-skip">skip</span>';
    return '<span class="badge b-none">not decided</span>';
  }

  function renderAccounts(){
    const accts = DATA.accounts.slice().sort((a,b)=>{
      if(SORT==='engaged'){ return (b.engaged-a.engaged) || (b.total-a.total); }
      return (b.total-a.total) || (b.engaged-a.engaged);
    });
    let rows = accts.map((a,i) => {
      const posts = a.posts.map(p => {
        const badges = '<span class="badge b-kind">'+esc(p.kind)+'</span>'
          + decisionBadge(p.decision)
          + (p.replied ? '<span class="badge b-replied">replied &#10003;</span>' : '');
        return '<a class="prow" href="'+esc(p.url)+'" target="_blank" rel="noopener">'
          + '<span class="ptxt">'+esc(p.text||'(no text)')+'</span>'+badges+'</a>';
      }).join('');
      return '<div class="acct" data-i="'+i+'">'
        + '<div class="arow">'
        +   '<span class="rank">'+(i+1)+'</span>'
        +   '<span class="who"><div class="nm">'+esc(a.name)+'</div><div class="hd">@'+esc(a.username)+'</div></span>'
        +   '<span class="num-cell">'+fmt(a.total)+'</span>'
        +   '<span class="num-cell"><b>'+fmt(a.engaged)+'</b></span>'
        +   '<span class="num-cell dim">'+fmt(a.replied)+'</span>'
        +   '<span class="chev">&#8250;</span>'
        + '</div>'
        + '<div class="drawer">'+ (posts||'<div class="note">no posts</div>') +'</div>'
        + '</div>';
    }).join('');
    return '<div class="controls">'
      + '<span class="hint">'+accts.length+' accounts · click a row to see posts</span>'
      + '<button class="sortbtn '+(SORT==='total'?'active':'')+'" data-sort="total">total posts</button>'
      + '<button class="sortbtn '+(SORT==='engaged'?'active':'')+'" data-sort="engaged">engaged</button>'
      + '</div>'
      + '<div class="table"><div class="thead">'
      +   '<span>#</span><span>account</span><span class="r">posts</span>'
      +   '<span class="r">engaged</span><span class="r">replied</span><span></span>'
      + '</div>'+rows+'</div>';
  }

  function renderFilter(){
    const r = DATA.range || {};
    const mn = r.date_min ? 'min="'+r.date_min+'"' : '';
    const mx = r.date_max ? 'max="'+r.date_max+'"' : '';
    const allActive = (START||END) ? '' : 'active';
    return '<div class="filterbar">'
      + '<span class="flabel">Range</span>'
      + '<input type="date" id="fstart" value="'+START+'" '+mn+' '+mx+'>'
      + '<span class="fdash">to</span>'
      + '<input type="date" id="fend" value="'+END+'" '+mn+' '+mx+'>'
      + '<button class="sortbtn" data-preset="today">today</button>'
      + '<button class="sortbtn" data-preset="7">7d</button>'
      + '<button class="sortbtn" data-preset="30">30d</button>'
      + '<button class="sortbtn '+allActive+'" data-preset="all">all</button>'
      + '<span class="spacer"></span>'
      + '<span class="rangehint">data '+esc(r.date_min||'?')+' &rarr; '+esc(r.date_max||'?')+'</span>'
      + '</div>';
  }

  function render(){
    const t = DATA.totals;
    if(typeof DATA.tracking === 'number'){ document.getElementById('tracking').textContent = DATA.tracking.toLocaleString(); }
    const scopeLbl = (START||END) ? ('Overview · '+(START||'earliest')+' to '+(END||'latest')) : 'Overview · all time';
    const autoNote = DATA.auto_decide ? '' :
      '<div class="note">Auto-decision is currently OFF (AUTO_DECIDE=0), so new posts are not scored automatically. '
      + 'Manual &ldquo;ask Boardy&rdquo; still runs and logs decisions here.</div>';
    document.getElementById('root').innerHTML =
        renderFilter()
      + '<div class="section-label">'+esc(scopeLbl)+'</div>' + renderCards(t) + autoNote
      + '<div class="section-label">Post types in the stream</div>' + renderKinds(DATA.kinds)
      + '<div class="section-label">Top accounts</div>' + renderAccounts();

    document.querySelectorAll('.sortbtn[data-sort]').forEach(b => b.addEventListener('click', () => {
      SORT = b.dataset.sort; render();
    }));
    document.querySelectorAll('.sortbtn[data-preset]').forEach(b => b.addEventListener('click', () => setPreset(b.dataset.preset)));
    const fs = document.getElementById('fstart'), fe = document.getElementById('fend');
    if(fs) fs.addEventListener('change', () => { START = fs.value; load(); });
    if(fe) fe.addEventListener('change', () => { END = fe.value; load(); });
    document.querySelectorAll('.arow').forEach(r => r.addEventListener('click', () => {
      r.parentElement.classList.toggle('open');
    }));
  }

  load();
</script>
</body>
</html>"""


def _report_data(start: str | None = None, end: str | None = None) -> dict:
    """Aggregate cumulative stream stats from the persisted logs.

    Optional start/end are YYYY-MM-DD (UTC) bounds on each post's created_at,
    inclusive. Decisions and replies are counted for posts within the range.
    """
    from collections import Counter

    # Posts — dedup by id, in-scope only (full history from disk).
    posts: dict[str, dict] = {}
    if FEED_FILE.exists():
        for line in FEED_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                p = json.loads(line)
            except json.JSONDecodeError:
                continue
            if _post_out_of_scope(p):
                continue
            pid = str(p.get("id") or "")
            if pid:
                posts[pid] = p

    # Available date range across ALL posts (for the filter UI bounds).
    all_dates = sorted(
        d for d in ((p.get("created_at") or "")[:10] for p in posts.values()) if d
    )
    date_min = all_dates[0] if all_dates else None
    date_max = all_dates[-1] if all_dates else None

    # Apply the optional date filter on created_at (YYYY-MM-DD, inclusive).
    if start or end:
        def _in_range(p: dict) -> bool:
            d = (p.get("created_at") or "")[:10]
            if not d:
                return False
            if start and d < start:
                return False
            if end and d > end:
                return False
            return True
        posts = {pid: p for pid, p in posts.items() if _in_range(p)}

    # Decisions — dedup by post id (latest wins).
    decisions: dict[str, dict] = {}
    if DECISIONS_FILE.exists():
        for line in DECISIONS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            pid = str(d.get("id") or "")
            if pid and d.get("action"):
                decisions[pid] = d

    # Replies actually posted — dedup by the tweet replied to.
    replied_ids: set[str] = set()
    if REPLIES_FILE.exists():
        for line in REPLIES_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            tid = str(r.get("in_reply_to") or "")
            if tid:
                replied_ids.add(tid)

    total_posts = len(posts)
    kinds = Counter(p.get("kind", "post") for p in posts.values())
    # Restrict decisions/replies to posts within the current filter.
    decided_reply = sum(
        1 for pid, d in decisions.items() if pid in posts and d.get("action") == "reply"
    )
    decided_skip = sum(
        1 for pid, d in decisions.items() if pid in posts and d.get("action") == "skip"
    )
    replied_ids = {tid for tid in replied_ids if tid in posts}

    accounts: dict[str, dict] = {}
    for pid, p in posts.items():
        author = p.get("author") or {}
        uname = author.get("username") or "unknown"
        acc = accounts.setdefault(uname, {
            "username": uname,
            "name": author.get("name", uname),
            "total": 0,
            "reply_decided": 0,
            "skipped": 0,
            "replied": 0,
            "engaged": 0,
            "posts": [],
        })
        acc["total"] += 1
        dec = decisions.get(pid)
        action = dec.get("action") if dec else None
        was_replied = pid in replied_ids
        if action == "reply":
            acc["reply_decided"] += 1
        elif action == "skip":
            acc["skipped"] += 1
        if was_replied:
            acc["replied"] += 1
        acc["posts"].append({
            "id": pid,
            "url": p.get("url"),
            "text": (p.get("text") or "")[:160],
            "kind": p.get("kind", "post"),
            "created_at": p.get("created_at"),
            "decision": action,
            "replied": was_replied,
        })
    for acc in accounts.values():
        acc["engaged"] = sum(
            1 for po in acc["posts"] if po["decision"] == "reply" or po["replied"]
        )
        acc["posts"].sort(key=lambda x: x.get("created_at") or "", reverse=True)

    top_accounts = sorted(accounts.values(), key=lambda a: a["total"], reverse=True)

    return {
        "generated_at": time.time(),
        "totals": {
            "total_posts": total_posts,
            "decided_total": decided_reply + decided_skip,
            "decided_reply": decided_reply,
            "decided_skip": decided_skip,
            "replied_actual": len(replied_ids),
        },
        "kinds": dict(kinds),
        "accounts": top_accounts,
        "auto_decide": AUTO_DECIDE,
        "tracking": _tracked_count(),
        "range": {"start": start, "end": end, "date_min": date_min, "date_max": date_max},
    }


class FeedHandler(BaseHTTPRequestHandler):
    server_version = "StreamFeed/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # quiet; stream thread does the logging

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/":
            self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/report":
            self._send(200, REPORT_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/api/report":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            start = (qs.get("start") or [None])[0] or None
            end = (qs.get("end") or [None])[0] or None
            self._send(200, json.dumps(_report_data(start, end)).encode(), "application/json")
        elif path == "/api/posts":
            with _posts_lock:
                posts = list(_posts)
            with _decisions_lock:
                decisions = dict(_decisions)
            with _ship_lock:
                ship_status = dict(_ship_status)
            body = json.dumps(
                {
                    "posts": posts,
                    "state": _state,
                    "decisions": decisions,
                    "ship_status": ship_status,
                    "auto": AUTO_DECIDE,
                    "tracking": _tracked_count(),
                }
            ).encode()
            self._send(200, body, "application/json")
        elif path == "/events":
            self._serve_sse()
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path != "/api/decide":
            self._send(404, b"not found", "text/plain")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode() or "{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, b'{"error":"bad request"}', "application/json")
            return
        post_id = str(req.get("id", ""))

        with _decisions_lock:
            cached = _decisions.get(post_id)
        if cached:
            self._send(200, json.dumps(cached).encode(), "application/json")
            return

        with _posts_lock:
            post = next((p for p in _posts if str(p.get("id")) == post_id), None)
        if post is None:
            self._send(404, b'{"error":"post not found"}', "application/json")
            return

        try:
            result = decision_engine.decide(post)
            with _decisions_lock:
                _decisions[post_id] = result
            _persist_decision(post, result)
            self._send(200, json.dumps(result).encode(), "application/json")
        except decision_engine.DecisionError as exc:
            self._send(200, json.dumps({"error": str(exc)}).encode(), "application/json")
        except Exception as exc:  # noqa: BLE001
            self._send(200, json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode(), "application/json")

    def _serve_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q: queue.Queue = queue.Queue(maxsize=200)
        with _subscribers_lock:
            _subscribers.append(q)
        try:
            # initial status
            self._sse_event("status", _state)
            while True:
                try:
                    env = q.get(timeout=15)
                    self._sse_event(env["kind"], env["payload"])
                except queue.Empty:
                    # heartbeat + status refresh
                    self._sse_event("status", _state)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with _subscribers_lock:
                if q in _subscribers:
                    _subscribers.remove(q)

    def _sse_event(self, name: str, data: dict) -> None:
        payload = f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()
        self.wfile.write(payload)
        self.wfile.flush()


def main() -> None:
    lib.load_env()
    _load_history()
    _load_decisions()
    _load_shipped()
    threading.Thread(target=_stream_loop, daemon=True).start()
    if AUTO_DECIDE:
        threading.Thread(target=_decision_worker, daemon=True).start()
        # Seed the most recent buffered posts so the existing feed fills in too.
        with _posts_lock:
            recent = list(_posts)[-AUTO_BACKLOG:]
        for p in recent:
            _enqueue_decision(p)
    server = ThreadingHTTPServer((HOST, PORT), FeedHandler)
    print(f"\n  Stream feed UI → http://{HOST}:{PORT}\n", flush=True)
    mode = "auto-running" if AUTO_DECIDE else "manual (click to run)"
    if SHIP_REPLIES:
        ship = (f"LIVE — approved replies POST to X (dedup {len(_shipped_ids)} known, "
                f"cap {SHIP_DAILY_CAP}/day, {_shipped_today_count()} shipped today)")
    else:
        ship = "OFF (SHIP_REPLIES=0) — dry-run, logs would-post but never posts"
    print(f"  Decision: {mode}. Auto-ship replies: {ship}.\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
