---
name: X
description: Use when building applications that interact with X (formerly Twitter) data. Agents should reach for this skill when working with posts, users, trends, direct messages, lists, spaces, or real-time streaming data. Use for search, analytics, content management, and social listening tasks.
metadata:
    mintlify-proj: x
    version: "1.0"
---

# X API Skill Reference

## Product Summary

The X API provides programmatic access to X's public conversation through modern REST endpoints. Build applications that read posts, publish content, manage users, analyze trends, and stream real-time data. The API uses **pay-per-usage pricing** with no subscriptions or commitments.

**Key resources:**
- Base URL: `https://api.x.com/2/`
- Authentication: Bearer Token (app-only) or OAuth 1.0a/2.0 (user context)
- Official SDKs: Python (`xdk`) and TypeScript (`@xdevplatform/xdk`)
- Primary docs: https://docs.x.com/x-api/introduction
- Comprehensive navigation: https://docs.x.com/llms.txt

## When to Use

Reach for this skill when:
- **Searching posts** — Find posts by keyword, hashtag, user, date, or content type (recent 7 days or full archive)
- **Managing posts** — Create, delete, or edit posts programmatically
- **User operations** — Look up users, manage follows, blocks, mutes, or get user timelines
- **Real-time streaming** — Connect to filtered stream for near real-time posts matching custom rules
- **Direct messages** — Send/receive private messages or manage conversations
- **Lists and spaces** — Create/manage curated lists or access live audio conversations
- **Analytics** — Retrieve engagement metrics, trends, or post analytics
- **Data collection** — Gather posts for research, monitoring, or analysis

## Quick Reference

### Authentication Methods

| Method | Use Case | Setup |
|:-------|:---------|:------|
| **Bearer Token** | App-only, public data | Get from Developer Console, pass as `Authorization: Bearer $TOKEN` |
| **OAuth 1.0a** | User context, private data | Requires API key, secret, and user tokens; sign requests |
| **OAuth 2.0** | User context with PKCE | Authorization code flow for web apps |
| **Basic Auth** | Enterprise APIs | HTTP Basic with username:password |

### Common Endpoints

| Task | Endpoint | Method |
|:-----|:---------|:-------|
| Look up user | `/2/users/by/username/{username}` | GET |
| Get user posts | `/2/users/{id}/tweets` | GET |
| Search recent posts | `/2/tweets/search/recent` | GET |
| Search all posts | `/2/tweets/search/all` | GET |
| Get post by ID | `/2/tweets/{id}` | GET |
| Create post | `/2/tweets` | POST |
| Delete post | `/2/tweets/{id}` | DELETE |
| Connect to stream | `/2/tweets/search/stream` | GET |
| Manage stream rules | `/2/tweets/search/stream/rules` | POST/GET |

### Field Parameters

Request additional data with field parameters:

```bash
# Post fields
?tweet.fields=created_at,public_metrics,author_id,lang

# User fields
?user.fields=created_at,description,public_metrics,verified

# Media fields
?media.fields=url,preview_image_url,alt_text
```

### Pagination

Use cursor-based pagination for large result sets:

```bash
# First request
?max_results=100

# Subsequent requests
?max_results=100&pagination_token=<next_token_from_previous_response>
```

Response includes `meta.next_token` and `meta.previous_token` for navigation.

### Rate Limits

Every response includes rate limit headers:

```
x-rate-limit-limit: 900
x-rate-limit-remaining: 847
x-rate-limit-reset: 1705420800
```

Most endpoints reset every 15 minutes. Check headers proactively to avoid hitting limits.

## Decision Guidance

### When to Use Search vs. Filtered Stream

| Scenario | Use Search | Use Filtered Stream |
|:---------|:-----------|:-------------------|
| Historical data | ✓ (full archive available) | — |
| Real-time monitoring | — | ✓ (6-7 sec latency) |
| One-time lookup | ✓ | — |
| Persistent rules | — | ✓ (up to 1,000 rules) |
| Polling for new data | ✓ (use `since_id`) | — (use stream instead) |

### When to Use OAuth 1.0a vs. OAuth 2.0

| Factor | OAuth 1.0a | OAuth 2.0 |
|:-------|:-----------|:----------|
| User context needed | ✓ | ✓ |
| Web app (PKCE) | — | ✓ |
| Mobile app | — | ✓ |
| Desktop app | ✓ | ✓ |
| Simpler setup | — | ✓ |
| Legacy compatibility | ✓ | — |

### When to Use Official SDK vs. Raw HTTP

| Scenario | SDK | Raw HTTP |
|:---------|:---|----------|
| Production code | ✓ | — |
| Prototyping/testing | ✓ | ✓ (with cURL) |
| Automatic pagination | ✓ | — |
| Rate limit handling | ✓ | Manual |
| Type safety needed | ✓ (TypeScript) | — |

## Workflow

### 1. Make Your First Request

1. **Get credentials** — Sign up at https://console.x.com, create an app, copy Bearer Token
2. **Choose endpoint** — Start with user lookup, post lookup, or recent search
3. **Make request** with cURL or HTTP client:
   ```bash
   curl "https://api.x.com/2/users/by/username/xdevelopers" \
     -H "Authorization: Bearer $BEARER_TOKEN"
   ```
4. **Parse response** — Primary data in `data` field, metadata in `meta`

### 2. Search Posts

1. **Build query** — Use operators: `from:user`, `#hashtag`, `"phrase"`, `has:images`, `lang:en`, `-is:retweet`
2. **Choose endpoint** — Recent (7 days) or all (full archive)
3. **Request with fields** — Add `tweet.fields=created_at,public_metrics,author_id`
4. **Handle pagination** — Check `meta.next_token`, loop until no token returned

### 3. Stream Real-Time Posts

1. **Create rules** — POST to `/2/tweets/search/stream/rules` with filter rules
2. **Connect to stream** — GET `/2/tweets/search/stream` with persistent connection
3. **Process Posts** — Parse JSON lines as they arrive (keep-alive every 20 sec)
4. **Handle disconnections** — Implement exponential backoff reconnect

### 4. Manage Posts

1. **Create** — POST to `/2/tweets` with `text` field (max 280 chars)
2. **Edit** — POST to `/2/tweets/{id}` with new text (creates new ID, preserves edit history)
3. **Delete** — DELETE `/2/tweets/{id}` (returns 204 No Content)
4. **Verify** — Check response status and `data.id` for created posts

### 5. Work with User Data

1. **Look up** — GET `/2/users/by/username/{username}` or `/2/users/{id}`
2. **Get timeline** — GET `/2/users/{id}/tweets` with pagination
3. **Manage relationships** — POST/DELETE to `/2/users/{id}/following`, `/2/users/{id}/blocking`, etc.
4. **Request fields** — Add `user.fields=description,public_metrics,verified`

## Common Gotchas

- **Minimal default fields** — Endpoints return only `id`, `text`, `edit_history_tweet_ids` by default. Always add `tweet.fields` or `user.fields` for additional data.
- **Expansions required for related data** — To get author details on a post, use `expansions=author_id` AND `user.fields=...`
- **Rate limit headers are advisory** — Check `x-rate-limit-remaining` before hitting limits; don't wait for 429 errors.
- **Pagination tokens expire** — Don't store tokens for later use; fetch fresh data if resuming pagination.
- **Stream requires persistent connection** — Don't close the connection after each message; keep it open and process lines as they arrive.
- **Stream keep-alive is blank lines** — Blank lines (`\r\n`) every 20 seconds are normal; only reconnect if no data or keep-alive for 20+ seconds.
- **Protected accounts invisible without auth** — Posts from protected accounts only visible if you're authorized; use OAuth for user context.
- **Search query length limits** — Recent search: 512 chars; full archive: 1,024 chars (4,096 for Enterprise).
- **Filtered stream rule limits** — Pay-per-use: 1,000 rules per project; Enterprise: 25,000+.
- **Post edits create new IDs** — Edited posts get new IDs; `edit_history_tweet_ids` array tracks all versions.
- **Deleted posts return 404** — Can't retrieve deleted posts; handle gracefully in batch operations.
- **Owned Reads pricing** — Your own posts, bookmarks, followers, likes cost $0.001 per resource (much cheaper than standard reads).

## Verification Checklist

Before submitting work with the X API:

- [ ] **Authentication** — Bearer Token or OAuth credentials are valid and not expired
- [ ] **Fields requested** — Added appropriate `tweet.fields`, `user.fields`, etc. for needed data
- [ ] **Pagination handled** — Loop continues until no `next_token` in response
- [ ] **Rate limits checked** — Monitoring `x-rate-limit-remaining` header; implementing backoff for 429
- [ ] **Error handling** — Checking HTTP status codes and parsing error responses
- [ ] **Stream connection** — Persistent connection maintained; reconnect logic implemented for disconnections
- [ ] **Query syntax** — Search queries use valid operators; tested with recent search first
- [ ] **Response parsing** — Handling both `data` and `errors` fields (partial success possible)
- [ ] **Character counting** — Posts validated for 280-character limit (use `twitter-text` library for accuracy)
- [ ] **Credentials secured** — Bearer tokens and OAuth secrets not hardcoded; using environment variables

## Resources

**Comprehensive navigation:** https://docs.x.com/llms.txt

**Critical documentation pages:**
1. [Make Your First Request](https://docs.x.com/make-your-first-request) — Quick start with cURL examples
2. [Search Posts](https://docs.x.com/x-api/posts/search/introduction) — Query operators and search endpoints
3. [Filtered Stream](https://docs.x.com/x-api/posts/filtered-stream/introduction) — Real-time streaming setup
4. [Authentication Overview](https://docs.x.com/fundamentals/authentication/overview) — Auth methods and setup
5. [Rate Limits](https://docs.x.com/x-api/fundamentals/rate-limits) — Endpoint-specific limits and headers
6. [Fields & Expansions](https://docs.x.com/x-api/fundamentals/fields) — Customize response data
7. [Response Codes & Errors](https://docs.x.com/x-api/fundamentals/response-codes-and-errors) — Error handling reference

---

> For additional documentation and navigation, see: https://docs.x.com/llms.txt