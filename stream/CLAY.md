# Clay → store usernames (Phase 1)

Clay sends usernames here. **Nothing hits X yet** — just saved locally.

## Clay config

| Field | Value |
|-------|-------|
| Method | `POST` |
| URL | `https://YOUR-TUNNEL-URL/webhook/stream/users` |
| Header | `Content-Type: application/json` |
| Header | `Authorization: Bearer YOUR_WEBHOOK_SECRET` |
| Body | `{ "username": "/Username Slug" }` |

## Test locally

```bash
curl -X POST http://localhost:8787/webhook/stream/users \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $WEBHOOK_SECRET" \
  -d '{"username": "XDevelopers"}'
```

## Response

```json
{
  "ok": true,
  "phase": "store_only",
  "added": ["xdevelopers"],
  "total_stored": 3,
  "pending_sync_to_x": 3,
  "synced_to_x": 0
}
```

See [WORKFLOW.md](WORKFLOW.md) for the full 3-phase plan.
