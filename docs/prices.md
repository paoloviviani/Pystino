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

## Where a price comes from

At discovery and import, for each model the first that has one wins:

1. the provider's own model list;
2. `prices` in the [catalogue](provider-catalogue.md#price-hints) or in your [file](add-provider-file.md), if you tick **Fill missing prices from public sources** (Anthropic and Mistral apply theirs without the tick);
3. the public price lists, only with that tick: [LiteLLM's price file](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json) and [models.dev](https://models.dev).

Otherwise you type the price on the model's row. A public list that says 0 for both input and output, or lacks one of them, has no price for that model (an embedding or rerank model needs no output price). A model can still be free in two cases: the provider's own list states 0 for it (a list read through `model_list` leaves it unpriced instead), or its provider's type is self-hosted.

Beside the tick, choose which list:

| Choice | What is taken |
|---|---|
| **Both, the higher price** (default) | for each rate, the higher of the two; a model or a cache rate that only one list has is taken from it |
| **LiteLLM** | LiteLLM's file only |
| **models.dev** | models.dev only |

Both lists are kept by volunteers. They can be late or wrong, so check a price against the provider's price page. Where models.dev lists a higher price for long prompts, that price is used for all prompts.

If a list cannot be read, the models that need it stay unpriced and you are told; this includes **Both** when only one of its two lists fails, because the other one alone could be lower. Try again, choose the list that works, or type the price. Audio is charged as text, so where models.dev lists a dearer audio price for a model, it gives no price unless the provider's own list says the model has no audio. Under **Both**, a model models.dev will not price per token (an image, video, speech, transcription or realtime model, such dearer audio, or a cost it cannot read) is not priced from LiteLLM alone either. **Refresh prices** reads only the provider's own prices.

Each list is read under the provider type's name, or the catalogue entry's [`price_file_tag` and `models_dev_tag`](provider-catalogue.md). models.dev is not read for a generic provider without `models_dev_tag`. For Ollama Cloud, a dated model name such as `deepseek-v4.1-flash:1017` is also looked up without the date, and the higher price counts.

The gateway downloads `https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json` and `https://models.dev/api.json` (about 8 MB) only when you tick and some model has no price yet. It sends no key and nothing about your users or your deployment. Allow both addresses if outgoing traffic is filtered.

**Where a provider reports no cost, the recorded cost is an estimate** from token counts and static token prices. This is so for Ollama Cloud and any other such provider: the provider's bill can differ, for example where its price changes with the time of day.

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
