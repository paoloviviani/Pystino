# Provider catalogue

For operators who want to add provider entries, or correct the region, retention or price facts the gateway ships with. The catalogue describes **known providers** in YAML: address, type, region, data retention and dated price hints. The built-in entries can be overridden by files you mount. It holds **no credential and creates no provider**, and is read **once at startup**.

When you add a provider you may pick an entry: type, address and name prefix are pre-filled. Region and retention are then read from the entry, so correcting a file and restarting updates every linked provider. Existing providers can be linked or unlinked in **Edit**; rows made before the catalogue are not linked. If an entry disappears, the provider keeps working and its region and retention become unknown. The **Providers** page shows each value's source; so does `GET /api/admin/provider-catalogue`.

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

**Price hints** are used at import when you tick *fill missing prices*: they apply to a model the provider lists without a price, ahead of the community file. A published price is never replaced. Anthropic publishes no prices, so its built-in table applies without the tick; Haiku 5.5 is listed at its higher tier so that short prompts may be overbilled rather than long ones underbilled. Update or override it when Anthropic changes prices. Mistral works the same way, with its list prices in USD; on its EU and US endpoints discovery multiplies token rates by 1.1, so write list prices in an override too. A model without a hint of its own takes the one of an alias the provider's list gives it.

## Merging

Entries merge by `id`, built-in first, later files winning. Each scalar is overridden on its own; `retention` per sub-field; `prices` per model, date and rate; an explicit `null` clears; a new `id` adds a provider. An override needs only `id` and what it changes:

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

OpenAI, Ollama Cloud, Anthropic, Mistral, Nebius, Melious, Eden AI, Tensorix, Cortecs, OpenRouter, Pystino, vLLM, SGLang, llama.cpp, Ollama (self-hosted) and Kokoro.

## Built-in facts: what they claim

Region and retention record only what each provider states on its own pages, with the source and date; nothing is inferred.

| Entry | Region | Retention |
|---|---|---|
| Mistral, Tensorix | `eu` | published |
| OpenAI | `us` | published |
| Anthropic, Nebius | `global` | published |
| Melious | none (router) | published |
| Cortecs, OpenRouter, Eden AI | none (routers) | `various`: the upstream decides |
| Ollama Cloud | `not-published` | `not_published` |
| Ollama (self-hosted), vLLM, SGLang, llama.cpp, Kokoro, Pystino | `not-published` | `not_published` |

Re-read the sources before relying on them for compliance, and correct a value with an override.

## When a built-in endpoint changes

A provider **keeps the address it was created with**. If a linked entry's address changes, **Providers** shows *catalogue endpoint differs* and a **Use catalogue endpoint** button. Region and retention follow the entry at once, so check the address matches.
