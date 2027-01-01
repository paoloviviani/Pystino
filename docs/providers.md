# Providers

For administrators. A **provider** is an endpoint with its credential (encrypted at rest). Its **type** says how to talk to it. Manage them on **Providers**. After adding one, import its [models](models.md): a provider alone serves nothing.

![The Providers page: each endpoint, its type, key and model count.](screenshots/providers.webp)

## Providers and plugins

Types cover OpenAI-compatible servers (generic), OpenAI, Anthropic, Mistral, Nebius, Melious, Eden AI, OpenRouter, Cortecs, Tensorix, Ollama Cloud, another Pystino, self-hosted vLLM, SGLang, llama.cpp and Kokoro (speech), the built-in document reader, and the search backends DuckDuckGo, Exa, Jina and Linkup. **Add provider** groups them as *Your own server (no price list)* and *Hosted services*.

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

Imported prices are a snapshot. **Refresh prices** (provider row) or **Refresh price from provider** (model page) lists the models whose published price differs; confirming adds a new price from that moment. Past requests keep their rate. Only the provider's own figures are used. For prices it does not publish, see [where a price comes from](prices.md#where-a-price-comes-from). Unchanged, dropped and unpriced models are left alone.

API: `GET /api/admin/providers/{id}/price-refresh` previews, `POST` applies (`model_ids` to limit).

## Ollama Cloud

The hosted service at <https://ollama.com>, not an Ollama server of your own. Billed from your prices. Ollama reports no cost, so the recorded cost is an estimate from token counts and static token prices.

1. In **Add provider**, choose **Ollama Cloud (OpenAI-compatible)**, paste a key from <https://ollama.com/settings/keys> and choose **Add**.
2. Choose **Test** on the provider's row. It asks Ollama for the account's balance, so it checks the key. Ollama allows 10 such requests a minute; past that, Test says the key was not checked.
3. On **Models**, choose **Discover from providers**. Context windows, pictures, tools, reasoning levels and decision models come from Ollama's own lists.
4. Tick **Fill missing prices from public sources** and keep **Both, the higher price**.
5. Check a price, import the models, and grant them to a group. `beam`, `clef:27b` and `clef-2:35b-a3b` are on neither public list: type their price on the row.

- **Who counts what.** Ollama reports each request's token counts, and no cost. Pystino computes tokens times price. Ollama charges the same, rounded up to the next $0.00001 for each request, so its bill is a little higher when you make many small requests.
- **Where prices come from.** LiteLLM's file and models.dev ([in which order](prices.md#where-a-price-comes-from)). A model in only one list takes that list's price.
- **DeepSeek costs double on weekdays 12:00-18:00 UTC**, and models.dev lists the lower rate, so keep **Both**. Pystino has one price per model: with the higher one, off-peak requests are recorded above what Ollama charges you. A model only models.dev lists is recorded at the lower rate at all hours, so check it.
- **Decision models.** `clef:27b` and `clef-2:35b-a3b` import as [decision models](decision-models.md), billed on input tokens only.
- **Changed on the way.** Ollama refuses an assistant message with no content and no tool calls, and, in a tool's schema, `true` or `false` directly under `properties` or inside `anyOf`. Pystino sends empty text, and `{}` for `true`. A property whose schema is `false` is left out, and so is a `false` branch of `anyOf` unless it is the only one. Booleans elsewhere are sent as they are, as is everything under `not` (where a change could reverse the meaning) and `properties` under `if` or `then`.

Not supported by Ollama Cloud:

- embeddings;
- pictures given as a link, and GIFs (send PNG or JPEG as base64);
- `tool_choice: "required"`, which is accepted and not obeyed;
- yes/no judging by a chat model, because no `logprobs` are returned.

## Deleting

A provider with models cannot be deleted, nor one a quota rule names.
