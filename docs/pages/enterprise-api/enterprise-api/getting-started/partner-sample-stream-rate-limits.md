# Enterprise rate limits — Partner + Sample Stream (negotiated)

> Privileged and Confidential. Negotiated per-contract enterprise rate limits provided directly by the X team for a "Partner + Sample Stream" package. These are **custom/elevated limits** and are higher than the standard pay-per-use baselines. **Limits are subject to change with advance notice.** For other endpoints not listed here, contact your account manager.

> **Source:** PDF supplied by the X team — `partner-sample-stream-rate-limits.pdf` (in this folder).
> **Added:** 2026-06-29.
> **Note:** Unlike the rest of this mirror, this page is not exported from docs.x.com; it documents a specific contract's elevated limits. Standard public limits live in the [v2 rate limits page](https://docs.x.com/x-api/fundamentals/rate-limits).

---

## Monthly Post Cap + environments

| Item | Value |
| :--- | :--- |
| Monthly Post Cap | 100 Million |
| Number of client apps/streams | 10 (4 prod, 3 dev, 3 staging) |

---

## Full-archive search

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| GET | `/2/tweets/counts/recent` | 500 / 15 min |
| GET | `/2/tweets/counts/all` | 2,500 / 15 min |
| GET | `/2/tweets/search/all` | 15,000 / 15 min |
| GET | `/2/tweets/search/recent` | 1,250 / 15 min |

---

## Filtered stream

| Item | Value |
| :--- | :--- |
| Number of Rules | 50,000 |
| Streaming Connections (per endpoint) | 3 |
| Streaming Recovery | enabled |

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| POST | `/2/tweets/search/stream/rules` | 1,800 / 15 min |
| GET | `/2/tweets/search/stream/rules` | 1,800 / 15 min |
| GET | `/2/tweets/search/stream` | 300 / 15 min |

---

## Compliance

| Endpoint |
| :--- |
| `/2/users/compliance/stream` |
| `/2/tweets/compliance/stream` |

---

## Direct Messages lookup

| Method | Endpoint | Limit |
| :--- | :--- | :--- |
| GET | `/2/dm_events` | 300 / 15 min per user |
| GET | `/2/dm_conversations/:dm_conversation_id/dm_events` | 300 / 15 min per user |
| GET | `/2/dm_conversations/with/:user_id/dm_events` | 300 / 15 min per user |

---

## Manage Direct Messages

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| POST | `/2/dm_conversations/` | 57,600 / 24 hr |
| POST | `/2/dm_conversations/:dm_conversation_id/messages` | 57,600 / 24 hr |
| POST | `/2/dm_conversations/with/:participant_id/messages` | 57,600 / 24 hr |

---

## Analytics

| Method | Endpoint | User limit |
| :--- | :--- | :--- |
| GET | `/2/users/media/analytics` | 300 / 15 min |
| GET | `/2/users/tweets/analytics` | 300 / 15 min |

---

## Follower graph

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| GET | `/2/users` | 1,500 / 15 min |
| GET | `/2/users/:id/following` | 1,000 / 15 min |
| GET | `/2/users/:id/followers` | 1,000 / 15 min |

---

## Timelines

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| GET | `/2/users/:id/tweets` | 10,500 / 15 min |
| GET | `/2/users/:id/mentions` | 5,500 / 15 min |

---

## Volume stream

| Method | Endpoint |
| :--- | :--- |
| GET | `/2/tweets/sample/stream` |

---

## Tweets lookup

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| GET | `/2/tweets` | 1,250 / 15 min |
| GET | `/2/tweets/:id` | 1,250 / 15 min |

---

## Users lookup

| Method | Endpoint | App limit |
| :--- | :--- | :--- |
| GET | `/2/users` | 1,500 / 15 min |
| GET | `/2/users/:id` | 500 / 15 min |
| GET | `/2/users/by` | 1,250 / 15 min |

---

## Media upload

| Method | Endpoint | Limit |
| :--- | :--- | :--- |
| POST | `/2/media/upload` | user: 1,000 / 15 min |
| GET | `/2/media/upload` | user: 1,000 / 15 min · app: 1,000 / 15 min |
| POST | `/2/media/subtitles/create` | user: 1,000 / 15 min |
| POST | `/2/media/subtitles/delete` | user: 1,000 / 15 min |
| POST | `/2/media/metadata/create` | user: 1,000 / 15 min |

---

## v2 Account Activity API

| Item | Value |
| :--- | :--- |
| Handles | 7,500 |
| Webhooks | 7 |
