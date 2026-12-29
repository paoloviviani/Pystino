# Prices

For administrators: how the cost of a request is computed. Prices are **per model**, effective-dated and **append-only**: a change never rewrites past requests. Everything is accounted in one currency, `GATEWAY_BILLING_CURRENCY` (default `EUR`, in `deploy/.env`). Choose it before you add prices: changing it later converts nothing.

## Three cost figures, one meaning each

| Figure | Meaning |
|---|---|
| `cost` | what **we charge**; quotas and reports read it |
| `computed_cost` | our arithmetic: usage × our prices |
| `upstream_cost` | the provider's own figure, when reported |

The [billing mode](providers.md#billing-mode) picks whether `cost` follows our prices or the provider's report. Where a provider set to report gives nothing (for example a disconnected stream), we bill from our prices and mark it `own_prices_fallback`.

**A model with no price costs nothing in the records, so no cost limit applies to it**, unless its provider is billed at the cost it reports: that counts when each request ends. You still pay the provider. The provider list counts unpriced models: treat that count as something to fix.

## What is billed

| Kind | Unit |
|---|---|
| chat, decision | input and output per million tokens; cache read and write rates optional (without them, input rate) |
| embedding, rerank | input tokens |
| image | per image, per size, plus per extra megapixel, or tokens ([Images](images.md#price-of-an-image)) |
| transcription | per minute of audio, metered per second ([Speech](speech.md#price-of-audio)) |
| speech | per million characters of the text sent, or input tokens estimated by the gateway; audio output is not priced ([Speech](speech.md#price-of-speech)) |
| OCR | per page |
| search | per request (below) |

Cache tokens are counted per each vendor's convention: OpenAI's prompt count includes them, Anthropic's excludes them.

A price in another currency (OCR, image and token prices) is refused; a search price or reported cost in another currency is converted at the day's rate.

A provider's own server-side web search inside chat is charged at the model's `per_search` rate.

## Web search: a price per request

`POST /v1/search` and the passthrough are billed per request at a price per backend, set on **Web search**. It may differ from the vendor's invoice.

| State | Meaning |
|---|---|
| no price set | cost 0, reported as unpriced: the total is a floor |
| price 0 | you settle the vendor's bill yourself |
| any price | price × requests |

A tier price overrides the backend's (the `text` tier: page text on a backend that charges for it; Eden AI uses the engine as tier). Every search is billed whether or not the vendor answered. Searches made before a price existed stay at 0.

A search price in a currency with no rate available is recorded unpriced and logged.

## Estimated figures

A client that disconnects mid-stream is billed from an estimate of what was seen. Reasoning the provider never streamed is not counted, so the record can be lower than the provider's bill. Reports count such rows apart from providers that sent no usage.

## Refreshing

[Refresh prices](providers.md#refreshing-prices-from-the-provider) from the provider, or add a price on the model page. A request is charged at the prices in force when it starts.
