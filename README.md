# X Enterprise API Documentation (Local Mirror)

Offline mirror of the official [X Developer Platform](https://docs.x.com) Enterprise API documentation, fetched for use in Cursor and other AI tools.

**Source:** https://docs.x.com  
**Last fetched:** 2026-06-25  
**Not affiliated with X Corp.** — re-run `./scripts/fetch-docs.sh` to refresh.

## What's included

| Path | Contents |
|------|----------|
| `docs/pages/enterprise-api/` | 342 Enterprise API reference pages (Account Activity, streams, webhooks, search, compliance, etc.) |
| `docs/pages/enterprise-gnip-2.0/` | 14 legacy GNIP/PowerTrack docs (Search API, PowerTrack, Engagement API, etc.) |
| `docs/full-bundle/llms-full.txt` | Complete X platform docs (~8 MB) — X API v2, Enterprise, Ads, SDKs |
| `docs/indexes/` | Source indexes (`llms.txt`, `skill.md`, `AGENTS.md`) |

## Using in Cursor

**Quick reference in chat**

```
@docs/pages/enterprise-api/introduction.md
@docs/pages/enterprise-gnip-2.0/x-api/enterprise-gnip-2.0/fundamentals/search-api.md
```

**Full context (large)**

Attach or reference `docs/full-bundle/llms-full.txt` when you need the entire doc set in one file.

**Project rule**

This repo includes `.cursor/rules/x-enterprise-api-docs.mdc` so agents know where to look.

**Refresh docs**

```bash
./scripts/fetch-docs.sh
```

## Key entry points

- [Enterprise API intro](docs/pages/enterprise-api/enterprise-api/introduction.md)
- [Account Activity API](docs/pages/enterprise-api/enterprise-api/account-activity/introduction.md)
- [PowerStream](docs/pages/enterprise-api/enterprise-api/powerstream/introduction.md)
- [GNIP Search API (legacy)](docs/pages/enterprise-gnip-2.0/x-api/enterprise-gnip-2.0/fundamentals/search-api.md)
- [PowerTrack API (legacy)](docs/pages/enterprise-gnip-2.0/x-api/enterprise-gnip-2.0/powertrack-api.md)

## Official live resources

- Docs: https://docs.x.com
- Enterprise index: https://docs.x.com/enterprise-api/llms.txt
- Docs MCP (live search): https://docs.x.com/mcp
- Sample code (GitHub): https://github.com/xdevplatform
