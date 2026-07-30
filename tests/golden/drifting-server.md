# mcp-prefix-drift report

*Prefix drift* — when a server's `tools/list` response is not byte-stable across calls or replicas, so a caching client cannot reuse its prompt prefix and re-pays for the whole catalog.

## Ranked

| server | status | drift_rate | classification | variants | catalog tokens | schema_share |
| --- | --- | --- | --- | --- | --- | --- |
| example-docs | ok | 0.250 | order_drift | 2 | 158 | 46.8% |

## example-docs

- url: `https://mcp.example.com/mcp`
- status: ok
- captured: 2026-01-01T00:00:00+00:00
- MCP-Protocol-Version: 2026-07-28

### tools/list

- items: 2
- samples: 4 ok / 4 requested
- variants: 2
- drift_rate: 0.250 = (2 - 1) / 4
- classification: `order_drift` — not byte-stable: same tools, different array order, so a caching client cannot reuse its prefix.
- ttlMs: present=True consistent=True values=[300000]
- cacheScope: present=True consistent=True values=['global']

| instance | samples | variants | internally stable |
| --- | --- | --- | --- |
| `x-served-by=replica-a` | 2 | 1 | yes |
| `x-served-by=replica-b` | 2 | 1 | yes |

**Finding:** each observed instance is internally stable but they disagree with each other.

- variant 1 `order_drift` (first seen sample 1, 2x, digest `2f0d8c3e523e`)
  - same items, different array order: search_documents@0->1, fetch_document@1->0

### Catalog weight (tool bloat)

- token source: `offline-estimate` (model `test-model`)
- tools: 2
- total catalog tokens: 158
- mean / median tokens per tool: 76.0 / 76.0
- schema tokens: 74 (schema_share 46.8%)
- extra-field tokens: 7
- longest description: `search_documents` (17 tokens)

| heaviest tool | tokens | description tokens |
| --- | --- | --- |
| `search_documents` | 90 | 17 |
| `fetch_document` | 62 | 15 |
- note: Token figures are an OFFLINE ESTIMATE (~chars/3.5), not a measurement. Set ANTHROPIC_API_KEY (or run `ant auth login`) for exact counts.
- note: Per-tool figures are marginal costs measured one tool at a time; they do not sum to the total because the tool block has fixed framing overhead.
- note: 7 tokens come from title/outputSchema/annotations, which clients inject but the Anthropic tools schema does not carry; those are counted as text.

### Projected monthly re-billing

> Projection, not measurement. It assumes a caching client, that every session re-fetches the catalog, and the sessions/day figure below. The client decides whether to honour ttlMs at all; this tool only measures whether the server makes caching possible.

| model | $/month | formula |
| --- | --- | --- |
| `test-expensive` | $5.33 | 0.2500 (drift_rate) x 1000 (sessions/day) x 30 (days) x 158 (catalog tokens) x ($5.00 - $0.50)/MTok = $5.33/month |
| `test-cheap` | $1.07 | 0.2500 (drift_rate) x 1000 (sessions/day) x 30 (days) x 158 (catalog tokens) x ($1.00 - $0.10)/MTok = $1.07/month |

- prices for `test-expensive`: tests/fixtures/pricing.toml (retrieved 2026-01-01)
- prices for `test-cheap`: tests/fixtures/pricing.toml (retrieved 2026-01-01)
- assumptions: `{"connections": 2, "days_per_month": 30, "interval_ms": 500, "pricing_file": "tests/fixtures/pricing.toml", "samples": 4, "sessions_per_day": 1000}`
