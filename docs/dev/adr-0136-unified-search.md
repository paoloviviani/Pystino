# 136 — Pystino offers one search API; vendor plugins translate; the passthrough stays

Date: 2026-12-03

## Status

Draft (owner decision 2026-12-03; for a follow-up release). Supersedes
[ADR 0071](../../../ai-stack/docs/adr/0071-the-gateway-meters-search-it-does-not-translate-it.md)
("the gateway meters search; it does not translate it") except for what
0071 kept, which this keeps: the verbatim passthrough, grants per backend row,
search backends off `/v1/models`, search on its own console screen. Builds on
the group search policy and the narrow `POST /v1/search` that already revisited
0071 for one reason (a policy-chosen backend cannot be asked in its own dialect).

## Context

0071 refused a common search layer: one consumer (the chat), vendors that drift
(Exa's enum), and a broker's cost forever. It put one adapter per vendor in the
chat. Since then:

- a group's search policy names the backend, so the chat cannot know the dialect
  it must speak; the gateway grew a three-field unified route for exactly that;
- the chat's per-vendor adapters are the thing that has to change every time a
  backend is added (Jina, DuckDuckGo, now Eden AI, which is itself a router over
  six engines).

The owner's direction: adding a search vendor must never touch the chat again.
0071's concern, that a common layer is maintained knowledge, is accepted: that
knowledge belongs beside the other vendor facts the plugins already hold
(ADR 0032), with the traps they document.

## Decision

**`POST /v1/search` is the one search API; each backend plugin translates it.**
The passthrough `POST /v1/search/{backend}` is unchanged and remains the escape
hatch for anything vendor-specific.

### Request

```
{ "query": str (1..2000, redacted before any vendor sees it),
  "model": str?          the search backend by name, among the caller's grants;
                         absent: the billing group's search policy. "backend"
                         is the old spelling, kept; both, differing: 400
  "max_results": 1..10   default 5
  "include_text": bool   default false
  "freshness": "day"|"week"|"month"|"year"?   window back from now
  "language": str?       a language tag
  "include_domains": [str] (<=20), "exclude_domains": [str] (<=20)
  "vendor": {…}?         fields only one backend knows (<=10 keys) }
```

Unknown top-level fields stay a 400. Small on purpose: the 80% case.
`vendor` is the sanctioned place for the rest of that backend's small surface
(Eden's `engine`, Exa's `country` and `category`) without growing the common
shape; a key the backend does not know is a warning.

### Response

```
{ "results": [ { "title", "url", "snippet", "text"?, "published_at"?, "score"? } ],
  "model": str,                 the backend row as named
  "backend": str,               the plugin that ran (what the ledger records)
  "usage": { "requests": 1, "text_results"? },
  "warnings": [str],            empty when none
  "vendor"?: { "engine"?, "cost_usd"? } }
```

Optional fields are absent, never null or invented, when the vendor did not
supply them. `usage` is the unit the gateway meters (see below).

### Warnings, never a silent wrong answer

A plugin that cannot honour an option, or honours it approximately, says so in
`warnings` and does not pretend. A plugin that predates this ADR (a third-party
one with only `build_search_body`/`read_search_results`) keeps working: every
option beyond query and count is reported as ignored. The translation members are
duck-typed (`translate_search`, `read_search`) for the reason the form path is:
a new required protocol member would unmake installed plugins.

### What each vendor maps, and what it loses

| | Linkup | Exa | Eden AI | Jina / DuckDuckGo |
|---|---|---|---|---|
| depth | `standard`, always | `type` omitted (`auto`) | `/v3/search`: standard only | default |
| `include_text` | extract copied to `text`, warned | `contents.text`, 4000 chars; tier `text` | ignored, warned (no page text on this route) | ignored, warned |
| `freshness` | `fromDate` (date granularity; `day` warned) | `startPublishedDate` | ignored, warned | ignored, warned |
| `language` | none, warned | none, warned | none, warned | none, warned |
| domains | `includeDomains`/`excludeDomains` | same | `search_domain_filter`, no mixing, warned | warned |
| loses | score, images, language | snippet unless text, language, `category`/`type` beyond vendor field | dates, text, freshness, language; engine differences | everything beyond query |

Facts were read at source on 2026-12-03 and are cited in the plugin docstrings
(Linkup and Exa OpenAPI documents; Eden's web-search docs and its
unauthenticated `/v3/info/web/search`). Not re-read from schema: Exa's result
fields `publishedDate`/`score` and `costDollars.total` (the fetch did not reach
`SearchResult`); they are used from Exa's public documentation and tolerated when
absent. Eden's docs disagree on whether `cost` is credits or USD.

### Eden AI

Eden is one backend to the ledger (`own_search_backend = edenai_search`),
whichever engine ran: Eden is a router and per-engine ledger rows would be a
second routing layer. The engine is the `vendor.engine` request field, default
`linkup` (cheapest on Eden's list that takes domain filters); an unknown engine
runs the default with a warning. The plugin uses Eden's flat `POST /v3/search`
(Perplexity-shaped) rather than `/v3/universal-ai`, which would add `depth` and
`score` at the cost of a second body shape; `deep` stays reachable through the
passthrough. The Eden *provider* work (PR #79, plugin `edenai`) is not needed:
this plugin shares no code with it and needs only its own provider row and key,
so it merges cleanly in either order (the one line both touch is the registry).

### Metering

Unchanged in kind: one request is one `own_search_requests` count, taken before
the call and kept on failure; quotas, grants and the redaction of the query are
as on the current route. Per request, and for what a vendor charges extra:
**page text records the ledger tier `text`** (`own_search_tier`), which the
existing per-tier `SearchPrice` override already prices. No new column and no
migration. Only a call that actually asked the vendor for page text records it
(Exa today); a vendor that returns text at no extra charge records no tier. The
reservation is made at the backend-wide price and settled at the tier's, which is
the existing behaviour for tiers. A vendor-reported cost (`costDollars`, Eden's
`cost`) is returned as `vendor.cost_usd` and is never billed from.

### Grants

Per backend model row, as today. `model` resolves through the same
access-checked path; an ungranted name is a 404, never a fallback to the policy.

### Errors

One normalised envelope on `POST /v1/search`:
`{"error": {"message", "type": "search_backend_error", "code", "backend",
"vendor_status"}}`. The status says whose problem it is: vendor 402 or any
`payment-required` header (x402) is **402 `payment_required`**, with a message
that says the backend's key needs funding and never relays the vendor's payment
instructions (a wallet address is not the caller's business); 429 stays 429;
401/403 become 502 (the key is the operator's, not the caller's sign-in);
400/422 become 400 `search_request_rejected`; the rest 502. The ledger
`upstream_status` keeps the vendor's own number. The passthrough still returns
vendor errors verbatim.

### What stays passthrough

Vendor tiers and depths (Linkup `deep`, Exa `deep-reasoning`, Eden `deep`),
structured and sourced-answer outputs, images, and any vendor field not in the
table. The passthrough records no tier and cannot redact the query, as in 0071.

## Consequences

- A new search vendor is a plugin and a registry line; the chat is unchanged.
- The gateway now maintains the common layer 0071 declined to: each plugin's
  mapping, and the warning text. Vendor drift lands here, with tests built from
  the documented schemas. Accepted.
- Response shape change (additive for readers of `results`/`backend`): `model`,
  `usage`, `warnings` are always present. The error body on a vendor refusal
  changes from the vendor's verbatim body to the envelope; a client that read
  the vendor's message now reads `error.message`, which includes it.
- The unified route never offers a depth, so the ledger records a tier only for
  page text.
