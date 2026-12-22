# Web search

For developers, and for administrators who choose the search backends. Pystino offers **one search API** and translates it for each backend, so a client needs no vendor dialect. The vendor's own API stays reachable as a passthrough.

| Route | What it is |
|---|---|
| `POST /v1/search` | one request and answer shape for any backend |
| `POST /v1/search/{backend}` | the vendor's own body in, its answer out, unchanged |

Both need a grant on the backend, count one request against quotas before the call, and use the key stored for the backend. Callers never see it. Administrators set backends, prices and who may search on **Web search** ([prices](prices.md#web-search-a-price-per-request)).

## `POST /v1/search`

```json
{"query": "european cloud providers", "model": "exa", "max_results": 5,
 "include_text": false, "freshness": "month", "language": "fr",
 "include_domains": ["europa.eu"], "exclude_domains": [], "vendor": {"category": "news"}}
```

| Field | Meaning |
|---|---|
| `query` | required, 1 to 2000 characters; redacted before the vendor sees it |
| `model` | the backend, by name, among those you are granted (`backend` still works). Omitted: your billing group's search policy decides |
| `max_results` | 1 to 10, default 5 |
| `include_text` | page text per result, default false; costs extra on some backends |
| `freshness` | `day`, `week`, `month` or `year` back from now |
| `language` | a language tag |
| `include_domains`, `exclude_domains` | up to 20 each |
| `vendor` | fields for one backend; unknown ones come back as warnings |

An unknown top-level field is a 400.

```json
{"results": [{"title": "…", "url": "https://…", "snippet": "…", "text": "…",
              "published_at": "2026-11-02T00:00:00.000Z", "score": 0.61}],
 "model": "exa", "backend": "exa",
 "usage": {"requests": 1, "text_results": 1}, "warnings": [], "vendor": {"cost_usd": 0.012}}
```

`text`, `published_at` and `score` appear only if the backend gave them. **Read `warnings`**: it names every option the backend ignored or approximated. `vendor.cost_usd` is the vendor's own figure and is not what you are charged.

### What each backend does

| | Linkup | Exa | Eden AI | Jina, DuckDuckGo |
|---|---|---|---|---|
| `include_text` | the extract again, warned | yes (4000 characters) | ignored | ignored |
| `freshness` | yes (`day` may reach two days) | yes | ignored | ignored |
| `language` | ignored | ignored | ignored | ignored |
| domains | yes | yes | include or exclude, not both | ignored |
| `score` / `published_at` | no / yes | yes / yes | no / yes | no / no |
| `vendor` | none | `country`, `category` | `country` (some engines) | none |

Exa returns no snippet unless you ask for page text.

A search model's entry in `GET /v1/models?include=search` lists what it acts on:

```json
{"id": "exa", "kind": "search",
 "search": {"unified": true, "options": ["freshness", "include_text"], "vendor_fields": ["category"]}}
```

### Errors

```json
{"error": {"message": "…", "type": "search_backend_error", "code": "payment_required", "backend": "exa", "vendor_status": 402}}
```

| `code` | HTTP | Meaning |
|---|---|---|
| `payment_required` | 402 | the backend's key is missing or unfunded: an administrator must fix it |
| `backend_rate_limited` | 429 | the vendor is rate limiting, or out of credit |
| `backend_credentials_rejected` | 502 | the vendor rejected the stored key |
| `search_request_rejected` | 400 | the vendor refused an option combination |
| `backend_error`, `backend_challenge` | 502 | a vendor failure, or a bot challenge instead of results |

The search is counted whether or not the vendor answered.

## Eden AI: each engine is a search model

Eden AI offers several engines (`deepseek`, `firecrawl`, `linkup`, `perplexityai`, `tavily`, `zai`) with different prices and options. Each is its own search model that you import, grant and price:

- **Import** on **Models**, *Discover from providers*, on an Eden search provider. Each engine becomes `<provider>-<engine>` with Eden's published per-request price, unless a price exists. Grant them on **Web search**.
- A request's `vendor.engine` is ignored with a warning. On the passthrough, a body naming another engine is refused (400 `search_engine_not_granted`).
- An existing provider's single model keeps running `linkup`.

A published price may differ from what Eden charges; compare with `vendor.cost_usd`.

## The passthrough

`POST /v1/search/{backend}` forwards the vendor's JSON and returns its answer, errors included. Use it for what the unified shape does not cover (Linkup `deep`, Exa `deep-reasoning`). **The query is not redacted here**, and no tier is recorded.

## For chat clients

1. Read the backend's `search` object once and send only the options it lists. An older gateway has none: send `query`, `model` and `max_results` only.
2. Treat `published_at` and `score` as optional, and show `warnings` when not empty.
3. `payment_required` and `backend_credentials_rejected` are administrator problems: stop retrying. `backend_rate_limited` may be retried later.
