# Provider catalogue

To add a provider the console does not list, start with [Add a provider with a file](add-provider-file.md); this page is the reference.

For operators who want to add provider entries, or correct the region, retention or price facts the gateway ships with. The catalogue describes **known providers** in YAML: address, type, region, data retention and dated price hints. The built-in entries can be overridden by files you mount. It holds **no credential and creates no provider**, and is read **once at startup**.

When you add a provider you may pick an entry: type, address and name prefix are pre-filled. Region and retention are then read from the entry, so correcting a file and restarting updates every linked provider. Existing providers can be linked or unlinked in **Edit**; rows made before the catalogue are not linked. If an entry disappears, the provider keeps working and its region and retention become unknown. `GET /api/admin/provider-catalogue` shows which file each value came from.

## The operator directory

`GATEWAY_PROVIDERS_DIR`: default `/etc/pystino/providers.d` if it exists; if you set it, it must exist. Files `*.yaml` and `*.yml` are read in name order. In `deploy/compose.yaml`, `./providers.d` (or the folder in `PYSTINO_PROVIDERS_DIR`) is mounted there, read-only. After an edit: `docker compose restart gateway`.

## File format

```yaml
providers:
  - id: mistral                      # required: layers merge on it
    name: Mistral AI                 # required once merged
    plugin: mistral                  # required once merged: an installed type
    base_url: https://api.eu.mistral.ai/v1
    prefix: ""
    region: eu
    region_note: Hosted in the EU by default.
    retention:
      status: published              # published | various | not_published
      zero_data_retention: false
      zero_data_retention_available: true
      retention_days: 30
      trains_on_customer_data: false
      note: Per our DPA of 2026-03-01.
    sources:
      - url: https://example.org/dpa
        retrieved: 2026-10-23
        covers: retention
    prices:
      mistral-large-latest:
        - effective_from: 2026-01-01
          input_per_mtok: "2.00"
          output_per_mtok: "6.00"
          currency: EUR
```

| Field | Notes |
|---|---|
| `id` | lower-case letters, digits, `.`, `_`, `-` |
| `description`, `notes` | text shown in the console |
| `base_url` | http(s), no credentials; omit for the type's default |
| `base_url_example` | placeholder only, never used |
| `region` | a tag: `eu`, `us`, `global`, `various`, `not-published`. The last two read as unknown to routing |
| `retention.*` | absent means **unknown**, not "no" |
| `zero_data_retention` / `_available` | on by default / obtainable |
| `sources` | replaced as a whole by an override |
| `prices` | `input_per_mtok` and `output_per_mtok`, or `per_image`, `per_page`, `per_minute`, `per_mchar`; `cache_read_per_mtok`, `cache_write_per_mtok` optional |

## Reading a provider's list, and facts by hand

```yaml
providers:
  - id: example
    name: Example
    plugin: generic
    base_url: https://api.example.com/v1
    price_file_tag: example_ai
    model_list:
      currency: USD
      price_per: million_tokens        # or: token
      fields:
        input_price: pricing.prompt
        output_price: pricing.completion
        cache_read_price: pricing.input_cache_read
        cache_write_price: pricing.input_cache_write
        context_window: limits.max_context_length
        max_output_tokens: limits.max_completion_tokens
        reasoning_efforts: reasoning.supported_efforts
      inputs:
        image: capabilities.vision
      features:
        tools: capabilities.function_calling
        reasoning: capabilities.reasoning
        json_mode: capabilities.json_mode
    models:
      "example-model":
        kind: chat
        context_window: 262144
        input_modalities: [text, image]
        features: [tools, reasoning]
        reasoning_efforts: [none, medium]
```

**`model_list`** says where each value is in the provider's model list.

- Every part is optional. `currency` and `price_per` go together, and any price field needs both. There is no default unit. A currency the list states for a model wins over yours. A model for which it states two different ones is left unpriced.
- A path is names separated by dots. There are no expressions, defaults or templates.
- In `inputs` and `features`, a value counts when it is `true`. Where the path reaches a list, the rest of the path is looked up in that list (`tags.vision`).
- A field you do not name is read as usual. A price that is missing, negative or not a number leaves the model unpriced, and an unpriced model cannot be imported. It is never taken as free. An embedding or rerank model needs no output price.
- A model whose input and output prices are both 0 in the list is left unpriced, unless the list states its currency and has the rate that bills that kind of model: per page for OCR, per minute or second for transcription, per image for images, per million characters for speech. Image, page and audio rates are not converted. To import a model that really is free, type 0 when you import it, or write 0 for it under `prices`.
- Leave `cache_write_price` out when the list says 0 but the provider's price page does not: cached writes are then billed at the input rate.
- A self-hosted type (vLLM, SGLang, llama.cpp) takes no `currency`, `price_per` or price fields, because its models are free here: a wrong path would go unnoticed. The rest of `model_list` works. For a server that charges, use `plugin: generic`.
- Only a type that reads its list the generic way accepts it. A type that fetches its own list (Anthropic, Mistral and others) refuses it, and the gateway does not start.
- **Refresh prices** uses it too.

**`models`** states facts by hand, under the provider's own model names. A fact written here replaces what the list says. It describes a model the provider lists and never adds one. Prices go in `prices`, which are dated.

**`price_file_tag`** is the provider's name in LiteLLM's price file, when it differs from the type's. **Fill missing prices from LiteLLM** then looks there under this name. An entry there whose input and output prices are both 0 is ignored, because the file lists local models as free under the same name as a hosted service.

**`thinking_field`** is the message field in which the provider reads a model's earlier thinking: `reasoning_content`, `reasoning` or `reasoning_text`. An Ollama server of your own, for example, reads only `reasoning`. On Chat Completions requests, thinking that a client sent back under another of these names is moved to this one, after redaction. A message that already has text in this field is sent as it is. Without `thinking_field`, requests are not changed. The Anthropic and Mistral types refuse it.

**`price_source`** is `models.dev/<entry id>`, for a provider that publishes no prices; the id uses lower-case letters, digits, `.`, `_` and `-`. [models.dev](https://models.dev) is a third party's list kept by volunteers. Self-hosted types refuse the field. A price comes from the first of: the provider's list, `prices`, models.dev, and LiteLLM's file when **Fill missing prices from LiteLLM** is ticked. With `price_source`, `prices` and models.dev apply without the tick, in **Refresh prices** too.

- Only models the provider lists, matched by exact id.
- The highest rate per kind of token across the base price and the long-prompt prices (`tiers`, `context_over_200k`). Dearer reasoning tokens set the output rate. Audio rates are not read.
- No input or output rate, or 0 for both, is no price. An embedding or rerank model needs no output price.
- If models.dev cannot be read or lacks the entry, discovery and import tell you and leave those models unpriced. A refresh then fails and writes nothing.

The gateway requests `https://models.dev/api.json` at discovery, import and refresh of a provider whose entry has the field, and only when some listed model has no price yet. It sends no key and nothing about the deployment or its users.

## Price hints

**Price hints** are used at import when you tick *fill missing prices* (or always, with `price_source`): they apply to a model the provider lists without a price, ahead of the community file. A published price is never replaced. Anthropic publishes no prices, so its built-in table applies without the tick; Haiku 5.5 is listed at its higher tier so that short prompts may be overbilled rather than long ones underbilled. Update or override it when Anthropic changes prices. Mistral works the same way, with its list prices in USD; on its EU and US endpoints discovery multiplies token rates by 1.1, so write list prices in an override too. A model without a hint of its own takes the one of an alias the provider's list gives it.

## Merging

Entries merge by `id`, built-in first, later files winning. Each scalar is overridden on its own; `retention` per sub-field; `prices` per model, date and rate; `models` per model and field; `model_list` and `sources` are replaced whole. An explicit `null` clears a single value (a field, a `retention` sub-field, a price rate, a fact under `models`) or the whole `model_list`; `null` for `retention`, `sources`, `prices` or `models` as a whole changes nothing. A new `id` adds a provider. An override needs only `id` and what it changes:

```yaml
providers:
  - id: mistral
    retention:
      zero_data_retention: true
      retention_days: 0
      note: Zero-data-retention addendum signed 2026-05-12.
  - id: in-house
    name: In-house vLLM
    plugin: generic
    base_url: http://vllm.internal:8000/v1
    region: eu
```

## Validation

A bad file **stops the gateway**, naming the file and every problem. Unknown keys are refused (a typo must not silently drop a residency rule), types are strict, secrets are refused (a field named like one, `sk-…` values, URL credentials), and each entry needs a `name` and an installed `plugin`.

## The built-in entries

OpenAI, Anthropic, Mistral, Nebius, Melious, Eden AI, Tensorix, Cortecs, OpenRouter, Ollama Cloud, Pystino, vLLM, SGLang, llama.cpp and Kokoro.

## Built-in facts: what they claim

Region and retention record only what each provider states on its own pages, with the source and date; nothing is inferred.

| Entry | Region | Retention |
|---|---|---|
| Mistral, Tensorix | `eu` | published |
| OpenAI | `us` | published |
| Anthropic, Nebius, Ollama Cloud | `global` | published |
| Melious | none (router) | published |
| Cortecs, OpenRouter, Eden AI | none (routers) | `various`: the upstream decides |
| vLLM, SGLang, llama.cpp, Kokoro, Pystino | `not-published` | `not_published` |

Re-read the sources before relying on them for compliance, and correct a value with an override.

## When a built-in endpoint changes

A provider **keeps the address it was created with**. If a linked entry's address changes, **Providers** shows *catalogue endpoint differs* and a **Use catalogue endpoint** button. Region and retention follow the entry at once, so check the address matches.
