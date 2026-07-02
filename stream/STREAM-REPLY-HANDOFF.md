# X Stream-Reply Agent — Engineering Handoff

> **Goal:** proactively reply (as Boardy) to organic posts from a tracked set of X users
> coming through the **filtered stream**, *without* those users having tagged Boardy.
> This is a **new, separate workflow** from the existing inbound `@boardyai` mention flow.
>
> **Status:** prompt written + validated; full pipeline proven locally against the live
> stream (decision + draft reply). **Not wired to production** — see "What eng must build."

---

## 1. TL;DR

- New prompt **`x-stream-reply-agent`** decides *whether* and *how* to reply to each streamed post, and writes the reply, in a single model call (same pattern as `x-mention-agent`).
- It is adapted from `x-mention-agent` with **two structural additions**: a hard **Step 0 scope gate** (skip anything that mentions Boardy, isn't from a tracked author, or is a repost/retweet — posts, quotes & replies are in scope; reposts are also short-circuited in code) and a **Step 1 reply-worthiness** rubric (12 post types + signals), because we're now joining conversations proactively rather than answering summons.
- **Model:** `gpt-5.4`, `reasoningEffort: medium` (identical to the mention agent). Runs via OpenAI **`/v1/responses`** (reasoning + tools requires the Responses API, not chat completions).
- A local, read-only preview tool (feed viewer + decision engine) is included to validate behavior against the live stream. It **never posts**.
- **Biggest open item:** `search_network` must be wired to the real matching-service for tailored recommendation replies (currently stubbed → no-match fallback). Also: production stream-consumer, posting path, dedup, and the **1,000-rule cap** problem for 23k users.

---

## 2. Where things live

### Production prompt (boardy-gtm repo)
```
packages/prompts/prompts/boardy-server/x/
  x-stream-reply-agent.config.yaml      # NEW — model/variables config
  x-stream-reply-agent.content.md       # NEW — the prompt (canonical, full text)
  x-mention-agent.config.yaml           # existing mention flow (reference)
  x-mention-agent.content.md            # existing mention flow (reference)
```
Production tool wiring to model after: `apps/boardy-server/src/x-mentions/x-mention-agent.service.ts`
(defines `search_network`, `scrape_url`, `propose_reply`, `skip_mention` and calls `searchService.searchAnonymous`).

### Local preview tooling (x-enterprise-api-docs repo)
```
scripts/
  feed_server.py        # local web feed (http://127.0.0.1:8888) + auto-run decision worker
  decision_engine.py    # renders the prompt, calls gpt-5.4 via /v1/responses, runs the 4 tools
  stream_lib.py         # X filtered-stream rule management, auth, state
  x_stream.py           # CLI: add/remove/sync users to stream rules
  rank_users.py         # rank tracked users by followers, swap top-N onto the stream
stream/
  users-state.json      # local store of tracked users + cached follower metrics
  feed.jsonl            # persisted feed posts (Boardy-mention posts filtered out)
```

---

## 3. The flow

```mermaid
flowchart TD
    A[Tracked users<br/>from:username rules] --> B[X Filtered Stream<br/>GET /2/tweets/search/stream]
    B --> C{Scope gate<br/>Step 0}
    C -- mentions @boardyai --> X1[DROP → mention workflow owns it]
    C -- not a tracked author --> X2[DROP]
    C -- in scope --> D[x-stream-reply-agent<br/>gpt-5.4 / medium]
    D --> E{Reply-worthy?<br/>Step 1 rubric}
    E -- no --> S[skip_mention]
    E -- yes --> F{Recommendation<br/>opportunity? Step 3}
    F -- yes --> G[search_network] --> H[propose_reply<br/>anonymized tease / no-match fallback]
    F -- no --> I[propose_reply<br/>persona reply: cheer/peer/witty/etc.]
    H --> J[Post reply to X]
    I --> J
    S --> K[Do nothing]
```

**Step-by-step:**
1. **Stream in** — filtered stream emits posts authored by tracked users (`from:username` rules).
2. **Scope gate (Step 0)** — drop anything that mentions/tags `@boardyai` (separate mention workflow owns those), isn't from a tracked author, or is a repost/retweet (posts, quotes & replies are in scope; reposts skipped, enforced in code too).
3. **Decide + write (one call)** — `x-stream-reply-agent` runs the rubric, optionally calls `search_network`/`scrape_url`, and ends by calling exactly one of `propose_reply` (with `replyText`, `category`, optional `dmPrefillText`) or `skip_mention`.
4. **Post** — production posts the `replyText` to X (and builds the DM deep-link from `dmPrefillText`). *Not yet built here.*

There is **no separate reply-writing model** — the decision and the reply text come out of the same `gpt-5.4` call via the `propose_reply` tool, exactly like the mention agent.

---

## 4. The new prompt

### Config (`x-stream-reply-agent.config.yaml`)
```yaml
name: x-stream-reply-agent
kind: prompt
description: Decides whether and how Boardy should reply to posts from the X filtered stream.
model: gpt-5.4
reasoningEffort: medium
variables:
  boardy_handle:
    type: string
  unified_auto_reply_enabled:
    type: boolean
```

### Tools (unchanged from mention agent)
- `search_network(query)` — searches Boardy's network. **Required** before recommendation replies.
- `scrape_url(url)` — reads a public URL; non-terminal.
- `propose_reply(reasoning, replyText, dmPrefillText?, category)` — reply. `category` is `auto-reply` (posts immediately) or `manual-reply` (human approval) depending on `unified_auto_reply_enabled`.
- `skip_mention(reasoning)` — do not reply.

Every evaluation **must** end in exactly one of `propose_reply` / `skip_mention`.

### The two NEW sections (verbatim)

**Step 0 — Scope gate (the hard rules):**
> This workflow ONLY handles organic posts from the people Boardy tracks on the filtered stream. All non-negotiable conditions must be true, or you immediately `skip_mention`:
> 1. The post must be authored by a tracked stream user. The filtered stream only delivers posts from tracked accounts, so this is normally satisfied — but if a payload ever surfaces a post that is not from a tracked author, `skip_mention`.
> 2. The post must NOT mention @{{boardy_handle}}. If the post `@`-mentions, tags, or directly addresses @{{boardy_handle}} in any form, it is OUT OF SCOPE for this workflow. `skip_mention` immediately with reasoning "mentions Boardy — handled by the mention workflow." A separate mention-reply workflow owns every post that tags Boardy.
> 3. The post must not be a repost/retweet. Original posts, quote tweets, and replies are all in scope. If the post is a plain repost/retweet (no original commentary), it is OUT OF SCOPE — `skip_mention` immediately.

> **Enforced in code too:** `decision_engine.decide()` short-circuits to a skip (no model call) for any post whose `kind` is not `post`/`quote`/`reply`, and `feed_server._enqueue_decision()` won't even queue reposts. So the post-type rule is guaranteed regardless of the model.

**Step 1 — Reply-worthiness rubric** (`<reply_worthiness>`): 12 high-signal post types
(direct asks, fundraising, hiring, job-seekers, milestones, crowd-sourcing questions, open
networking, relocation, pain-points, partnerships, viral/on-theme threads, industry/AI topics)
plus tone/format/timing signals and deprioritization rules. Full text in the prompt file.

> Full prompt text is the source of truth: `x-stream-reply-agent.content.md` in boardy-gtm.

---

## 5. Differences vs `x-mention-agent`

| Aspect | `x-mention-agent` (existing) | `x-stream-reply-agent` (new) |
|---|---|---|
| **Trigger** | Inbound posts that **tag `@boardyai`** | Organic posts from **tracked users** via filtered stream (usually no tag) |
| **Input payload** | mention payload | post payload |
| **Variable** | `mention_handle` | `boardy_handle` |
| **Step 0** | *(none)* | **NEW scope gate** — skip if mentions Boardy, not a tracked author, or is a repost/retweet (posts, quotes & replies in scope; also enforced in code) |
| **Step 1** | "Is the mention actually directed at you?" | **"Is this post worth replying to?"** + `<reply_worthiness>` rubric |
| **Boardy tag** | High intent (the whole point) | **Out of scope** → skip (the mention flow owns it) |
| **Engagement bar** | Lower — someone summoned Boardy | **Higher** — proactive; "reply like you happened to see something useful," never "saw your post" |
| **Reply modes** | implicit | explicit set: matchmaker / helpful peer / cheerleader / thoughtful add / curious question / witty |
| **Steps 2–4** | Pro access → recommendation → general reply | **Same** (Pro access → recommendation → general reply) |
| **Tools** | search_network, scrape_url, propose_reply, skip_mention | **Same** |
| **Identity / personality / privacy / style / DM-prefill rules** | — | **Unchanged** (copied) |
| **Model** | gpt-5.4 / medium | gpt-5.4 / medium (**same**) |

**Net:** identity, tools, privacy, tone-matching, recommendation flow (Step 3), and DM-prefill
behavior are all preserved. The only material changes are the **scope gate** and the
**proactive reply-worthiness rubric** — everything else mirrors the mention agent so behavior
stays consistent across both workflows.

---

## 6. Models in the X reply pipeline (for context)

| Prompt | Model | Notes |
|---|---|---|
| `x-stream-reply-agent` | `gpt-5.4` (reasoning: medium) | NEW — decides + writes stream replies |
| `x-mention-agent` | `gpt-5.4` (reasoning: medium) | Existing — decides + writes mention replies |
| `x-prospect-filter` | `Qwen/Qwen3.5-35B-A3B` | Cheap gate; blocks bots/spam/adult-promo upstream |
| `boardy-pro-x-reply` | `deepseek-v4-flash` | One-off Pro launch campaign reply writer (not in this loop) |

`gpt-5.4` + function tools + reasoning **must** use OpenAI `/v1/responses`. Chat Completions
rejects this combination (`Function tools with reasoning_effort are not supported ... use /v1/responses`).

---

## 7. What's built locally (preview only)

- **`feed_server.py`** — connects to the live filtered stream, renders a read-only feed at `http://127.0.0.1:8888`, and **auto-runs the prompt on every in-scope post** (toggle `AUTO_DECIDE=0`; backlog seed `AUTO_BACKLOG`). Decisions stream to the UI over SSE. Boardy-mention posts and Boardy's own posts are filtered out so the feed matches the workflow scope.
- **`decision_engine.py`** — renders the real prompt (Liquid → system text), calls `gpt-5.4` via `/v1/responses` with the four tools, loops tool calls, returns `{action, reasoning, replyText, dmPrefillText, category, tools_used}`. **Posts nothing.**
- **`rank_users.py`** — ranks tracked users by follower count and swaps the top-N onto the stream rules (used to prioritize high-activity accounts).

**Local stubs (important):** `search_network` and `scrape_url` are **stubbed**. `search_network`
returns no matches, so recommendation posts use the prompt's documented **no-match fallback**
("I might know someone, DM me") — by design, with **no fabricated people**. Non-recommendation
posts (milestones, opinions, banter) are fully tailored even locally because they don't need the network.

---

## 8. What eng must build for production

1. **Wire `search_network` to the real matching-service** (makes recommendation replies tailored).
   - It's a single authenticated HTTP call (see `apps/boardy-server/src/search/search.service.ts` → `searchAnonymous`):
     `POST {MATCHING_SERVER_URL}/search/internal-search`, `Authorization: Bearer {MATCHING_SERVER_API_KEY}`,
     body `{ strategyVersion: 'v1', query: { searchText, limit, exclude, ... } }`.
   - In production this is already injected; reuse `SearchService`. (Locally it's stubbed because the endpoint may be VPN/internal-only.)
2. **Production stream consumer** — run the filtered-stream connection as a durable service (reconnect/backoff, dedup on tweet id, ordering). The local `feed_server.py` loop is a reference, not production-grade.
3. **Posting path** — take `propose_reply` output and post to X (reply), and build the DM deep-link from `dmPrefillText` (server owns the URL; never put URLs in `replyText`/`dmPrefillText`). Honor `category` routing (`auto-reply` posts immediately; `manual-reply` → Slack approval) and `unified_auto_reply_enabled`.
4. **Scope enforcement belt-and-suspenders** — the prompt's Step 0 drops Boardy-mention posts, but also exclude them at the consumer (and confirm the mention workflow and stream workflow don't double-process the same tweet).
5. **Rate / cost controls** — high-follower accounts post a lot; add throttling, daily caps, and reuse the existing `x-prospect-filter` style gate if desired to cut model spend before `gpt-5.4`.
6. **Publish the prompt** — register `x-stream-reply-agent` via the prompts package publish flow (Redis/PromptLayer) so boardy-server can load it.

### Infra issue to resolve: the 1,000-rule cap
- Target is **~23,543 tracked users**, but the current X token is on a tier with a **hard 1,000 filtered-stream rule cap** (one `from:username` rule per user → only ~990 fit; currently live).
- Options for full coverage:
  - **Packed OR-rules** — `(from:a OR from:b OR ...)` to fit many users per rule (rule length limits apply: ~1,024 chars standard / ~2,048 enterprise). This is the realistic path to 23k on the current tier.
  - **Upgrade to an enterprise tier** (25,000+ rules).
- The local tooling currently runs ~990 single-user rules, re-ranked to the highest-follower accounts.

---

## 9. How to run the local preview

```bash
cd x-enterprise-api-docs
# .env needs X_BEARER_TOKEN (stream) and OPENAI_API_KEY (decision preview).
python3 scripts/feed_server.py         # → http://127.0.0.1:8888  (auto-runs decisions)
AUTO_DECIDE=0 python3 scripts/feed_server.py   # manual: click "ask Boardy" per post
```
- Model override (if the key lacks `gpt-5.4`): `DECISION_MODEL=gpt-5.4-mini`.
- Prompt path override: `STREAM_PROMPT_PATH=/abs/path/to/x-stream-reply-agent.content.md`.
- The preview is **read-only** — it connects to the stream and calls the model, but never posts or replies.
