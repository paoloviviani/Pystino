# Providers

For administrators. A **provider** is an endpoint with its credential (encrypted at rest). Its **type** says how to talk to it. Manage them on **Providers**. After adding one, import its [models](models.md): a provider alone serves nothing.

![The Providers page: each endpoint, its type, key and model count.](screenshots/providers.webp)

## Providers and plugins

Types cover OpenAI-compatible servers (generic), OpenAI, Anthropic, Mistral, Nebius, Melious, Eden AI, OpenRouter, Cortecs, Tensorix, another Pystino, self-hosted vLLM, SGLang, llama.cpp and Kokoro (speech), the built-in document reader, and the search backends DuckDuckGo, Exa, Jina and Linkup. **Add provider** groups them as *Your own server (no price list)* and *Hosted services*.

You can also add your own entries with a file, for a service or server that speaks OpenAI's or Anthropic's API: see [Add a provider with a file](add-provider-file.md). In **Add provider** they appear under *From your files*.

The type decides headers, what cost figure can be read and whether it is a provider or a **router**. See [Routers and other gateways](routers.md) and [Self-hosted servers](self-hosted.md).

Mistral refuses fields it does not know, so on chat completions to a Mistral (direct) provider, `max_completion_tokens` is sent as `max_tokens`, and earlier reasoning a client sends back (`reasoning_content`, `reasoning` or `reasoning_text` on an assistant message) is sent as a `thinking` content part ahead of the text. The reply goes the other way: Mistral's reasoning models answer with `content` as a list of parts, which OpenAI-compatible clients refuse, so the gateway gives the client the thinking as `reasoning_content` and the answer as a string `content`, streamed or not. A reply with other parts too (references, images) keeps its list, without the thinking.

A provider can be filled in from the [catalogue](provider-catalogue.md), which also supplies its region and retention. With `GATEWAY_UPSTREAM__BASE_URL` set, a fresh deployment gets one `default` provider.

On a provider's row: **Edit**, test, **Refresh prices**, **Mark healthy** (when out of credit), and delete.

## Billing mode

Each provider is charged by **your prices** or by the **cost the provider reports**, where its type can read one ([Prices](prices.md#three-cost-figures-one-meaning-each)).

## A provider that is out of credit

When an upstream refuses because the account has no credit (HTTP 402, or an error saying so such as "Insufficient Balance" or `insufficient_quota`), the provider is marked **Out of credit**. Rate limits, bad keys and content refusals do not count. The caller still gets the provider's own error.

While marked:

- aliases skip it, except one real request every ten minutes to test it;
- a success clears the mark; if all of an alias's targets are marked, none is skipped;
- direct calls to its models still go through;
- the console shows the badge and time;
- administrators get **one mail per incident** (none without mail configured).

**Mark healthy** on the row clears it at once. Use it when the refusal was not about the whole account, for example one model that needs its own subscription. The mail names the refused model and quotes the answer. Users' own providers are never marked.

## Refreshing prices from the provider

Imported prices are a snapshot. **Refresh prices** (provider row) or **Refresh price from provider** (model page) lists the models whose published price differs; confirming adds a new price from that moment. Past requests keep their rate. Only the provider's own figures are used, except for a catalogue entry with [`price_source`](provider-catalogue.md), such as Ollama Cloud. Unchanged, dropped and unpriced models are left alone.

API: `GET /api/admin/providers/{id}/price-refresh` previews, `POST` applies (`model_ids` to limit).

## Ollama Cloud

Pick **Ollama Cloud (OpenAI-compatible)** in **Add provider** and paste a key from <https://ollama.com/settings/keys>.

- **Who counts what.** Ollama reports each request's token counts. Pystino computes the cost from them and the model's price.
- **Where prices come from.** Ollama's model list has none. They come from [models.dev](https://models.dev), a third party's list ([how that works](add-provider-file.md#providers-without-prices-in-their-api)), and from the entry where models.dev is lower than [Ollama's price page](https://ollama.com/pricing) or has no price.
- **DeepSeek is billed at the peak price at all hours.** Ollama charges that on weekdays 12:00-18:00 UTC and half of it at other times. Pystino has one price per model, so off-peak requests are billed more than Ollama charges you, never less.
- **Clef is not supported** through this entry. `clef:27b` and `clef-2:35b-a3b` are decision models that answer only on `/v1/systemone`, which this type does not call. Do not import them.
- **Refresh prices** uses the entry's prices first, then models.dev, so it does not replace the DeepSeek peak price with a lower one.
- **Test does not check the key.** Ollama gives its model list without one. Import a model and send it a request.

## Deleting

A provider with models cannot be deleted, nor one a quota rule names.
