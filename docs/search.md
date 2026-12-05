# Web search

Pystino offers **one search API** and translates it for each search backend,
so a client never learns a vendor's dialect and a new backend needs no client
change (ADR 0136). The vendor's own API stays
reachable, unchanged, as a passthrough for anything vendor-specific.

| Route | What it is |
|---|---|
| `POST /v1/search` | the unified API: one request shape, one answer shape, any backend |
| `POST /v1/search/{backend}` | the passthrough: the vendor's own body in, the vendor's own answer out, verbatim |

Both authenticate like every `/v1` route, check the caller's grant on the
backend, count one request against the quota and the ledger before the call,
and use the backend's own stored key. The caller never sees a vendor key.

## `POST /v1/search`

```json
{
  "query": "european cloud providers",
  "model": "exa",
  "max_results": 5,
  "include_text": false,
  "freshness": "month",
  "language": "fr",
  "include_domains": ["europa.eu"],
  "exclude_domains": [],
  "vendor": {"category": "news"}
}
```

| Field | Meaning |
|---|---|
| `query` | required, 1 to 2000 characters. Screened by redaction before any vendor sees it |
| `model` | the search backend, by name, among those you are granted. Omitted: your billing group's search policy decides. (`backend` is the old spelling and still works) |
| `max_results` | 1 to 10, default 5 |
| `include_text` | page text per result, default false. Costs extra on some backends |
| `freshness` | `day`, `week`, `month` or `year`: results from that window back from now |
| `language` | a language tag |
| `include_domains`, `exclude_domains` | up to 20 each |
| `vendor` | fields only one backend understands (below). Unknown keys come back as warnings |

An unknown top-level field is a 400, because the body is rebuilt for the
vendor and a dropped field would be silently ignored.

The answer:

```json
{
  "results": [
    {"title": "…", "url": "https://…", "snippet": "…", "text": "…",
     "published_at": "2026-11-02T00:00:00.000Z", "score": 0.61}
  ],
  "model": "exa",
  "backend": "exa",
  "usage": {"requests": 1, "text_results": 1},
  "warnings": [],
  "vendor": {"cost_usd": 0.012}
}
```

`text`, `published_at` and `score` are present only when the backend supplied
them. `warnings` names every option the backend ignored or approximated; read
it, because an option a backend cannot honour is never dropped silently.
`backend` is the plugin that ran, `vendor` is what the vendor said about how
it served the search (the engine, its own reported cost: informational, never
billed from).

### What each backend does

| | Linkup | Exa | Eden AI (`edenai_search`) | Jina, DuckDuckGo |
|---|---|---|---|---|
| `include_text` | the extract again as `text`, with a warning (no full-page text) | `contents.text` (4000 characters), ledger tier `text` | ignored, warning | ignored, warning |
| `freshness` | `fromDate` (a date: `day` can reach two days back, warned) | `startPublishedDate` | ignored, warning | ignored, warning |
| `language` | ignored, warning | ignored, warning | ignored, warning | ignored, warning |
| domains | `includeDomains` / `excludeDomains` | same | one `search_domain_filter`; include and exclude cannot be mixed (include wins, warning) | ignored, warning |
| `score` | no | yes | no | no |
| `published_at` | yes | yes | yes (Eden's `date`, as an ISO date; unparsable ignored) | no |
| `vendor` | none | `country` (two letters), `category` | `country` (tavily, perplexityai, firecrawl only). The engine is the search model's, not a field (below) | none |
| snippet | extract | none unless `include_text` | snippet | per backend |

Exa returns links and titles and no snippet unless page text is requested.

### Capability, read up front

A search backend's card on `GET /v1/models?include=search` (the listing a chat
already reads, bounded by your grants) carries a `search` object:

```json
{"id": "exa", "kind": "search",
 "search": {"unified": true,
            "options": ["exclude_domains", "freshness", "include_domains", "include_text"],
            "vendor_fields": ["category", "country"]}}
```

`unified: true` means this gateway accepts the unified fields on `POST
/v1/search`. `options` are the unified options *this backend acts on* (an
approximation counts and warns); any other option is accepted and answered as a
warning. `vendor_fields` are the `vendor` keys it reads. The field is null on
every other kind of model and absent from the card of an older gateway: a
missing `search` means send only `query`, `model` and `max_results`.

### Errors

A vendor refusal arrives as one envelope, and the HTTP status says whose
problem it is:

```json
{"error": {"message": "…", "type": "search_backend_error",
           "code": "payment_required", "backend": "exa", "vendor_status": 402}}
```

| `code` | HTTP | Meaning |
|---|---|---|
| `payment_required` | 402 | the backend's key is missing, unfunded or out of budget (a vendor `x402` challenge); an administrator must fund it |
| `backend_rate_limited` | 429 | the vendor is rate limiting, or out of credit (Linkup uses 429 for both) |
| `backend_credentials_rejected` | 502 | the vendor rejected the gateway's stored key |
| `search_request_rejected` | 400 | the vendor refused an option combination |
| `backend_error` | 502 | anything else, including vendor 5xx |
| `backend_challenge` | 502 | a keyless HTML backend answered a bot challenge instead of results |

The search is counted whether or not the vendor answered; the ledger keeps the
vendor's own status. Gateway errors (no search backend for your group, quota,
redaction block) keep their usual shape and codes.

## Eden AI: each engine is a search model

Eden AI runs one of six search engines (`deepseek`, `firecrawl`, `linkup`,
`perplexityai`, `tavily`, `zai`) and needs one named on every request; they
differ in price (0.00075 to 0.01 USD a request on Eden's public
`GET /v3/search/models`) and in what they take. So the **engine is an
administrator's decision**: each engine is its own search model that you enable,
grant and price like any other search backend, and the group's search policy (or
`model` in the request) picks it.

- **Import them.** On the Models screen, *Discover from providers* lists an Eden
  search provider's engines with Eden's published price per request; tick the ones
  you want. Each becomes a search model (named `<provider>-<engine>` unless you
  give a name) and its price is recorded for that engine as a per-request price
  (a tier of the backend's price history, named after the engine) unless you had
  already set one, which is kept. Importing grants nothing: grant each model on the
  Web search screen. If Eden's list cannot be read, the engines are offered with
  the prices Eden last published, marked as dated hints.
- **Per-engine prices.** The ledger records Eden as one backend (`edenai_search`)
  with the engine as the request's tier, priced at that engine's own price; an
  engine with no price of its own falls back to a backend-wide price if you set
  one. A cost limit reserves the engine's price before the call.
- **`vendor.engine` is no longer read.** A request that still carries it runs
  the model's engine and answers with a warning saying the field was ignored (a
  400 would break clients written against the old behaviour; honouring it would let
  a caller spend on an engine nobody granted). Each model's card advertises
  `country` only if its engine takes one.
- **The passthrough stays on the granted engine.** `POST /v1/search/{model}` fills
  in the engine when the body names none, and refuses (400
  `search_engine_not_granted`) a body naming another.
- **Existing providers keep working.** A provider created before this has one model
  (`upstream_model` `search`), which runs the default engine, `linkup`, at the
  backend-wide price if there is one. A new Eden search provider starts with that
  model on `linkup`.

The price list shows Linkup at 0.001; a call observed on 2026-12-03 reported
0.005. The ledger records what you set; `vendor.cost_usd` in each answer is how a
gap like that is found.

## Metering and prices

One call is one request on `own_search_requests`, counted before the call and
kept on failure. The price is per backend. A call that asked for page text on a
backend that charges extra for it records the ledger tier `text`, so you can
set a `text` price beside the backend's; without one the backend's price
applies. `usage.text_results` says how many results carried text.

## The passthrough

`POST /v1/search/{backend}` forwards the vendor's own JSON verbatim and returns
the vendor's answer, errors included, verbatim. Use it for what the unified
shape does not model: Linkup's `deep` depth, Exa's `deep-reasoning`, Eden's
`deep` through `/v3/universal-ai`. It cannot redact the query (it does not read
the body) and records no tier.

## For chat clients

Implement against `POST /v1/search` only:

0. Read the backend's `search` object on `GET /v1/models?include=search` once,
   and send only the options it lists (an older gateway's card has no `search`
   and answers 400 "Extra inputs are not permitted" to the new fields: send
   `query`, `model`, `max_results` only). Do not probe by refusal.
1. Send `{query, model, max_results, include_text?, freshness?}`. `model` is the
   backend the user picked (or omit it for the group's policy). Keep the vendor
   dialect out of the client.
2. Render `results[].title`, `url` and `snippet`; use `text` when you asked for
   it. Treat `published_at` and `score` as optional.
3. Show `warnings` to the model or the user when non-empty: it is how a
   backend says it did not do what you asked (a language it cannot filter on).
4. Handle the envelope by `error.code`. `payment_required` and
   `backend_credentials_rejected` are administrator problems, not the user's;
   say so and stop retrying. `backend_rate_limited` may be retried later.
5. A new backend or vendor needs no client change. Pass `vendor` only for
   settings you expose to the user (Eden's engine), and ignore keys you do not
   know.
