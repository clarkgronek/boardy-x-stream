# Project context & session log

Living record of how this repo was set up and what we built together.  
**Last updated:** 2026-06-25

---

## What this repo is

Local mirror of [docs.x.com](https://docs.x.com) Enterprise API documentation, plus tooling to manage **X filtered-stream rules** for tracking specific users — including a **Clay webhook** integration.

- **Local path:** `/Users/clarkgronek/Projects/x-enterprise-api-docs`
- **GitHub:** https://github.com/clarkgronek/x-enterprise-api-docs
- **GitHub account used:** `clarkgronek`

---

## Timeline of moves

### 1. Documentation mirror (not from GitHub xdevplatform)

- **Insight:** [github.com/xdevplatform](https://github.com/xdevplatform) has sample code/SDKs, not downloadable API docs.
- **Source of truth:** [docs.x.com](https://docs.x.com)
- **Downloaded via:** `scripts/fetch-docs.sh`
  - 342 Enterprise API pages → `docs/pages/enterprise-api/`
  - 14 legacy GNIP/PowerTrack pages → `docs/pages/enterprise-gnip-2.0/`
  - Full bundle (~8 MB) → `docs/full-bundle/llms-full.txt`
- **Cursor rule:** `.cursor/rules/x-enterprise-api-docs.mdc`

### 2. X API credentials

- **File:** `.env` (gitignored) — copied from `.env.example`
- **Verified working:**
  - Bearer token (app-only)
  - User OAuth as **@boardyai**
- **Never commit** `.env` or paste secrets in chat.

### 3. Filtered stream — track users by username

- **Goal:** Stream posts *from* a set of X users (not mentions/DMs — that's Account Activity API).
- **Mechanism:** X filtered stream rules `from:<username>` with tag `user:<username>`
- **CLI:** `scripts/x_stream.py`
  - `validate` — check usernames exist
  - `setup` — sync rules from `stream/users.txt`
  - `rules` — list active rules
  - `listen` — connect and print matching posts
- **Shared library:** `scripts/stream_lib.py`

**Pre-existing rule (untouched):**
- `boardyai-mentions`: `@boardyai -from:boardyai -is:retweet`

### 4. Clay webhook integration

- **Why:** Clay runs in the cloud — `localhost` fails with `ECONNREFUSED` because Clay hits *its own* localhost, not your Mac.
- **Webhook server:** `scripts/stream_webhook.py`
- **Local endpoint:** `POST http://localhost:8787/webhook/stream/users`
- **Health check:** `GET http://localhost:8787/health`
- **Auth:** `Authorization: Bearer <WEBHOOK_SECRET>` (in `.env`)
- **Clay guide:** `stream/CLAY.md`

**Clay HTTP API config:**
| Field | Value |
|-------|-------|
| Method | POST |
| URL | Public tunnel URL + `/webhook/stream/users` (see below) |
| Header | `Content-Type: application/json` |
| Header | `Authorization: Bearer <WEBHOOK_SECRET>` |
| Body | `{ "username": "/Username Slug" }` (Clay column reference) |

**Payload modes:**
- `{ "username": "handle" }` — add one user
- `{ "add": [...], "remove": [...] }` — patch
- `{ "mode": "sync", "usernames": [...] }` — replace full tracked list
- `"dry_run": true` — preview without changing X rules

**What the webhook does NOT do (X platform limit):**
- X rules are query strings only (`from:`, keywords, operators).
- Extra Clay fields (company, title, etc.) are **not** sent to X unless we build richer rules or store metadata locally for enrichment on incoming posts.

### 5. Public tunnel (temporary)

- **Tool installed:** `cloudflared` (via Homebrew)
- **Command:** `cloudflared tunnel --url http://localhost:8787`
- **Example URL used in session:** `https://yearly-damaged-teaching-pdas.trycloudflare.com`
- **Important:** Quick `trycloudflare.com` URLs are **temporary**. They change when the tunnel restarts. Clay must be updated with the new URL each time.
- **For a permanent URL:** deploy webhook (Railway/Fly/Render) or use a named Cloudflare tunnel / ngrok reserved domain.

### 6. First successful Clay → webhook → X flow

- **User sent from Clay:** `_saurabh`
- **Persisted:** `stream/users.txt`, `stream/users-state.json`
- **X rule created:** `user:_saurabh` → `from:_saurabh` (rule id `2070278800961576960`)

---

## Current stream state (as of 2026-06-25)

| Tag | Rule |
|-----|------|
| `boardyai-mentions` | `@boardyai -from:boardyai -is:retweet` |
| `user:_saurabh` | `from:_saurabh` |

**Tracked users (webhook-managed):** `_saurabh`

---

## Key files

| Path | Purpose |
|------|---------|
| `.env` | X API + webhook secrets (local only) |
| `.env.example` | Template for credentials |
| `stream/users.txt` | Usernames (updated by webhook) |
| `stream/users-state.json` | Webhook state (gitignored) |
| `stream/CLAY.md` | Clay setup instructions |
| `scripts/fetch-docs.sh` | Refresh docs from docs.x.com |
| `scripts/x_stream.py` | CLI for stream rules + listen |
| `scripts/stream_webhook.py` | HTTP webhook for Clay |
| `scripts/stream_lib.py` | Shared stream logic |

---

## Commands cheat sheet

```bash
# Refresh docs
./scripts/fetch-docs.sh

# Stream CLI
python3 scripts/x_stream.py rules
python3 scripts/x_stream.py listen

# Start webhook (keep running)
python3 scripts/stream_webhook.py

# Expose to Clay (temporary URL)
cloudflared tunnel --url http://localhost:8787

# Test webhook locally
curl -X POST http://localhost:8787/webhook/stream/users \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $WEBHOOK_SECRET" \
  -d '{"username": "XDevelopers", "dry_run": true}'
```

---

## Open / next steps

- [ ] Deploy webhook to a host with a **permanent URL** (so Clay doesn't need updating)
- [ ] Optional: store Clay metadata (company, title) and attach to incoming stream posts
- [ ] Optional: forward matching posts back to Clay or another webhook
- [ ] Re-run `./scripts/fetch-docs.sh` periodically to refresh docs mirror

---

## References

- X docs: https://docs.x.com
- Enterprise stream quickstart: `docs/pages/enterprise-api/enterprise-api/posts/filtered-stream/quickstart.md`
- Filtered stream webhooks (X → you): https://docs.x.com/x-api/webhooks/stream/introduction
- xdevplatform samples (code only): https://github.com/xdevplatform
