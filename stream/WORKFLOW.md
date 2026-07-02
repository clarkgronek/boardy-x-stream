# Two-phase workflow

## Phase 1 — Clay → our webhook (store usernames)

**Goal:** Collect usernames from Clay. No X API calls. Fast, no rate limits.

```
Clay row → POST /webhook/stream/users → saved locally
```

**Clay HTTP API column:**

| Field | Value |
|-------|-------|
| Method | `POST` |
| URL | `https://YOUR-TUNNEL-URL/webhook/stream/users` |
| Header | `Content-Type: application/json` |
| Header | `Authorization: Bearer YOUR_WEBHOOK_SECRET` |
| Body | `{ "username": "/Username Slug" }` |

Optional — include extra Clay columns (stored for later, not sent to X yet):

```json
{
  "username": "/Username Slug",
  "company": "/Company",
  "title": "/Title"
}
```

**Check what's stored:**

```bash
curl -H "Authorization: Bearer $WEBHOOK_SECRET" http://localhost:8787/webhook/stream/users
# or
python3 scripts/x_stream.py stored
```

Saved to:
- `stream/usernames/all.txt` — master list (all collected usernames)
- `stream/usernames/on-stream.txt` — already on X filtered stream
- `stream/usernames/pending.txt` — stored, not yet synced to X
- `stream/usernames/invalid.txt` — not found on X
- `stream/users-state.json` — full metadata (gitignored)

Re-export anytime:

```bash
python3 scripts/x_stream.py export --from-x
```

---

## Phase 2 — Push to X filtered stream (later)

**Goal:** Add stored usernames as X stream rules (`from:username`).

```bash
python3 scripts/x_stream.py sync
```

This calls X's rules API in a controlled way. We'll batch/queue this next.

**Check rules on X:**

```bash
python3 scripts/x_stream.py rules
```

---

## Phase 3 — Receive tweets (Enterprise, later)

**Goal:** X delivers matching posts to your Enterprise webhook URL.

Separate from our Clay webhook. Set up in X developer console.

---

## Start the webhook

```bash
python3 scripts/stream_webhook.py
cloudflared tunnel --url http://localhost:8787
```
