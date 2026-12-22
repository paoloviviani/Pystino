# Provider catalogue

The catalogue describes **known providers** in YAML: where each lives, which
behaviour plugin talks to it, which region it serves from, what it retains, and
optional dated price hints. It has two layers:

1. the **built-in catalogue**, shipped read-only in the image, and
2. an **operator directory**, mounted read-only into the gateway, whose files
   override built-in entries field by field and may add providers of their own.

So you can fix one price, record a retention policy your contract gives you, or
add a provider without waiting for a release, and upgrades still bring new
built-in entries. The catalogue is read **once, at startup**: a change applies
when the gateway restarts.

## What it is, and what it is not

The catalogue holds **no credential** and creates **no provider**. A provider
row (its encrypted API key, whether it is active, the models and grants behind
it) is still made by an administrator in the console. The catalogue supplies what
is true of the *kind* of provider.

The two are related by a link, `providers.catalogue_id`:

- **Creating** a provider in the console, you may pick a catalogue entry. The
  plugin, endpoint and model-name prefix are pre-filled from it (and you may
  change them); the entry id is stored on the row.
- **Nothing else is copied** into the database. Region and retention are read
  through the link each time they are needed, so correcting a file and
  restarting corrects every provider linked to it at once, with nothing stale
  left in a table.
- An existing provider can be **linked or unlinked** in its Edit dialog. Rows
  created before the catalogue existed are not linked automatically: guessing
  from the plugin name would attach region and retention claims nobody made.
- If a row names an entry the catalogue no longer has (you removed your own),
  the row keeps working, the Providers page flags it, and its region and
  retention count as unknown.

The Providers page lists every entry with its endpoint, region, retention and
price-hint count, and for each value says where it came from: **built-in**, or
**override** with the file that set it. `GET /api/admin/provider-catalogue`
returns the same, with the origin of every field.

## The operator directory

| | |
|---|---|
| Setting | `GATEWAY_PROVIDERS_DIR` |
| Default (unset) | `/etc/pystino/providers.d`, used if it exists |
| If set | must exist, or the gateway refuses to start |
| Files read | `*.yaml` and `*.yml`, in name order; other files are ignored |

In `deploy/compose.yaml` the host directory `./providers.d` (or
`PYSTINO_PROVIDERS_DIR`) is mounted read-only at `/etc/pystino/providers.d`, so
the default applies and nothing needs setting. An empty directory is fine.
After editing a file: `docker compose restart gateway`.

## File format

Each file has one top-level key, `providers`, a list of entries:

```yaml
providers:
  - id: mistral                      # required: the key the layers merge on
    name: Mistral AI                 # display name
    description: Hosted in the EU.   # optional
    plugin: mistral                  # a provider plugin (see /api/admin/provider-plugins)
    base_url: https://api.eu.mistral.ai/v1   # optional; the plugin's default if omitted
    prefix: ""                       # optional model-name prefix
    region: eu                       # lower-case tag: eu, us, eu-west, global, various, not-published
    region_note: Hosted in the EU by default; a US endpoint is optional.
    retention:
      status: published              # published | various (a router) | not_published
      zero_data_retention: false     # ZDR in force by default; leave out if unknown
      zero_data_retention_available: true   # ZDR can be had (request, contract, setting)
      retention_days: 30
      trains_on_customer_data: false
      note: Per our DPA of 2026-03-01.
    sources:                         # where the facts were read, and when
      - url: https://example.org/dpa
        retrieved: 2026-10-23
        covers: retention
    prices:                          # dated hints, per model id as the provider names it
      mistral-large-latest:
        - effective_from: 2026-01-01
          input_per_mtok: "2.00"     # per million tokens; quote decimals
          output_per_mtok: "6.00"
          currency: EUR
```

| Field | Notes |
|---|---|
| `id` | Required. Lower-case letters, digits, `.`, `_`, `-`. |
| `name` | Required once merged (built-in or override must set it). |
| `plugin` | Required once merged; must be an installed plugin. |
| `base_url` | `http(s)` with a host, no credentials in the URL. Omit to use the plugin's own default, where it has one. |
| `base_url_example` | A sample address shown as the field's placeholder, for a self-hosted type that has no endpoint of its own (`http://host:8000/v1`). Never used as the endpoint. |
| `notes` | A short list of per-vendor sentences the console shows when the entry is chosen: the server flags a self-hosted model needs. |
| `region` | A free-form lower-case tag. Routing rules compare tags, so be consistent. Three tags say how much is known rather than where: `global` (anywhere, no commitment), `various` (a router: the routed upstream decides) and `not-published` (the provider does not say). `various` and `not-published` reach routing as *unknown*, never as a place. |
| `region_note` | Plain words: is the region selectable, is there an EU option, what is not covered. |
| `retention.status` | `published`, `various` (a router) or `not_published`. Required of every built-in entry, so none ships blank. |
| `retention.zero_data_retention_available` | ZDR can be obtained. Unlike `zero_data_retention`, which is whether it is in force by default. |
| `sources` | A list of `url` (http or https), `retrieved` (the day it was read) and optional `covers`. An override replaces the whole list. The Providers page links them. |
| `retention.*` | Absent means **unknown**, which is not the same as "no". |
| `prices` | `effective_from` is a date. Give `input_per_mtok` and `output_per_mtok`, or `per_image` / `per_page`; `cache_read_per_mtok` and `cache_write_per_mtok` are optional. |

**Price hints** are used by model discovery and import when "fill missing
prices" is ticked: for a model the provider lists and publishes no price for, the
latest hint already in force is used before the community file, and the price
row is recorded with the source `catalogue_hint`. A price the provider publishes
is never replaced. A provider whose plugin has no other source of prices
(`anthropic`) has its hints applied without the tick, and the filled model also
takes its kind, modalities, features and limits from the listing.

## Merging

Entries are merged **by provider id**, and a file later in the name order wins
over an earlier one (built-in first, then the operator directory):

- every scalar is overridden **individually**: an override that names only
  `region` leaves the name, endpoint and the rest alone;
- `retention` merges **per sub-field**;
- `prices` merge **per model and `effective_from` date**, and per rate within a
  dated hint, so fixing one rate leaves its sibling rates and the other dates;
- an explicit `null` **clears** a value (`region: null`); leaving the key out
  keeps the lower layer's value;
- a new id adds a provider; built-in entries you do not mention are kept.

An override for an existing id therefore only needs its `id` and what it changes:

```yaml
# providers.d/local.yaml
providers:
  # The contract with Mistral gives us zero retention.
  - id: mistral
    retention:
      zero_data_retention: true
      retention_days: 0
      note: Zero-data-retention addendum signed 2026-05-12.

  # A price hint: both rates are needed when no lower layer has this one yet.
  # Once a hint exists (built-in, or an earlier file), a later file may name
  # just the rate it fixes and keep the rest of that hint.
  - id: nebius
    prices:
      meta-llama/Llama-3.3-70B-Instruct:
        - effective_from: 2026-06-01
          input_per_mtok: "0.13"
          output_per_mtok: "0.40"

  # A provider of our own.
  - id: in-house
    name: In-house vLLM
    plugin: generic
    base_url: http://vllm.internal:8000/v1
    region: eu
    retention:
      zero_data_retention: true
```

## Validation

The files are validated when the gateway starts. A bad file **stops the
gateway**, and the message (also logged at CRITICAL) names the file and the
field, for every problem at once:

```
override typo.yaml: providers[0].regoin: Extra inputs are not permitted (unknown key)
provider 'fresh' (from override new.yaml): plugin: required, and no layer sets it
```

- **Unknown keys are refused**, because a typo that is ignored is a residency
  rule that quietly does not apply.
- **Types are strict**: `zero_data_retention: "yes"` is an error, not a guess.
- **No secrets.** A field *named* like a secret (`api_key`, `secret`,
  `password`, `token`, `credential`, `authorization`, `bearer`, ...), or a value
  that looks like a key (`sk-...`), or credentials inside a URL, is refused.
  Keys live encrypted in the database and are entered in the console.
- After merging, each entry needs a `name` and an installed `plugin`.

## Region and retention in routing

Routing selection rules (`SelectionRule`, see [Model aliases](model-aliases.md))
see each candidate's catalogue facts as `candidate.region`,
`candidate.zero_data_retention` and `candidate.retention_days` (and the full
`candidate.facts`). `None` means unknown: a rule that excludes on a fact decides
for itself what an unknown provider means. The built-in rules do not use them;
residency and zero-data-retention rules are a later step.

## The built-in entries

OpenAI, Anthropic, Mistral, Nebius, Melious, Eden AI, Tensorix, Cortecs and OpenRouter ship
built in, with [Pystino](#pystino-as-an-upstream) (another gateway of this kind) and vLLM, SGLang and llama.cpp for [servers you run yourself](#self-hosted-servers-vllm-sglang-llamacpp). They state a region only where the provider commits to one (Mistral,
Melious and Cortecs: `eu`) and no retention claims at all: those are for you to record
from your own contract, in an override.

## Built-in facts: what they claim

The built-in entries record only what each provider states on its own pages
(documentation, privacy policy, DPA, trust centre), with the URL and the day it
was read under `sources`. Where a provider does not say, the value is left
empty or marked `not-published` / `not_published`; nothing is inferred. Routers
(Cortecs, OpenRouter, Eden AI, Melious) name no region, because the location is the
routed upstream's and varies with each setting; Cortecs, OpenRouter and Eden AI also
say `various` for retention, for the same reason, and keep the router's own policy
in the notes. Facts change: re-read the sources before relying on one for compliance,
and correct a value with an override file until a release carries the fix.

## When a built-in endpoint changes

A provider row **keeps the endpoint it was created with**: the catalogue
pre-fills `base_url` at creation and nothing is copied afterwards, so an
upgrade that moves a built-in entry (Nebius to the Token Factory host, Mistral
to the EU endpoint) does **not** rewrite existing rows. The Providers page marks
a linked row whose endpoint differs from its entry's with "catalogue endpoint
differs" and a **Use catalogue endpoint** button; or edit the provider and set
the endpoint by hand. Region and retention, which are read through the link,
follow the new entry at once, so check that the row's endpoint matches what the
entry now claims.

## Self-hosted servers: vLLM, SGLang, llama.cpp

Three presets for an OpenAI-compatible server you run. As with every vendor entry,
the provider's *type* is the protocol (OpenAI-compatible); the vendor is only the
plugin (`vllm`, `sglang`, `llamacpp`) and the entry's notes. Choose the entry
under **Provider** when adding one, type the server's address (the field shows
`http://host:8000/v1` as an example; nothing is pre-filled), and give a key only if
the server was started with one.

- **Free.** Every model the server lists imports with an explicit 0 for every unit,
  recorded with the price source `self_hosted_default` (the console says "free
  (self-hosted)"). Tokens are still counted, so quotas and usage reports work. A
  price you add yourself with a unit left blank stores 0 for that unit, and is
  recorded the same way. Paid providers are unchanged: a model with no price still
  cannot be imported.
- **What the server calls a model.** Where the server's model list states a `task`
  (speaches, Hugging Face style lists), discovery uses it: `automatic-speech-recognition`
  is transcription; `text-to-speech` is speech; `feature-extraction` and
  `sentence-similarity` are embedding; `text-generation` and `image-text-to-text` are chat; `text-to-image` is image. A
  model with any other task (`voice-activity-detection`, or one we do not know) is not
  offered, because no route could call it. No `task` means the usual inference.
- **What each server needs started with.** The console shows these under the entry.

    | Server | Tools | Reasoning | Other |
    |---|---|---|---|
    | vLLM | `--enable-auto-tool-choice --tool-call-parser <parser>` | `--reasoning-parser <parser>` | |
    | SGLang | `--tool-call-parser <parser>` (DeepSeek V4: `deepseekv4`) | `--reasoning-parser <parser>` (DeepSeek V4: `deepseek-v4`) | `--enable-cache-report` for cached-token figures |
    | llama.cpp | `--jinja` | | |

- **The server probe.** When the models of such a provider are listed (Discover),
  imported, or refreshed (**Check the server** on a model's page), the gateway
  asks the server what it is and what it can do, with at most one identity request
  and one small non-streaming chat request per model (`max_tokens` 128; at most 8
  models; each time-bounded):
    - *Identity:* vLLM `GET /version`, SGLang `GET /server_info` (then the older
      `/get_server_info`), llama.cpp `GET /props`; failing that, `owned_by` in
      `/v1/models`. A server of another kind than the preset is flagged.
    - *Context window:* vLLM and SGLang `max_model_len` from `/v1/models`;
      llama.cpp `default_generation_settings.n_ctx` from `/props`, which is the
      window of **one slot** (the configured context divided by `-np`).
    - *Tools:* proper `tool_calls` mean tools work. Tool-call markup in the answer
      (`<tool_call>`, `<|tool_call_begin|>`, `[TOOL_CALLS]`, DeepSeek's DSML) or a
      refusal naming the flag means the server's **parser is missing**: a warning
      says which flag to add (parser names other than DeepSeek's are given as examples, to check against the server's docs). Anything else is "unknown", and nothing is claimed.
    - *Reasoning:* a `reasoning_content` or `reasoning` field is noted; `<think>`
      text left in the answer is warned about. Otherwise it is left to you.
- **It proposes; you confirm.** Discovery shows the proposed window, features and
  `text` input, and the warnings, on each row; importing adopts them for the new
  model. On an existing model the probe writes nothing: it offers only what the
  model has none of (a missing window, features it lacks, empty modalities), as a
  button that fills the form, which you save. A value you set is never overwritten.
- **Not billed.** The probe's requests go from the control plane straight to your
  server, never through the metered request path, so they create no usage record,
  reserve no quota and bill nobody. They cost tokens on your own server only.
- **Default reasoning effort.** Any model can carry a default effort (`none`,
  `minimal`, `low`, `medium`, `high`, `xhigh`, `max`), set on the model's page and
  shown as `default_reasoning_effort` on `/v1/models`. The gateway applies it to a
  chat completion that names no `reasoning_effort` (or `reasoning` object); a
  request's own choice always wins, so a client needs no change. For SGLang
  serving DeepSeek V4 (a model name containing `deepseek-v4`), the plugin also
  switches thinking on, because that upstream thinks only when
  `chat_template_kwargs.thinking` is true: any effort except `none` sets it (unless
  the request already did) and is sent to SGLang unchanged; `none` sets it false and
  sends no effort.
  Other SGLang models are left alone; set their own switch with
  `chat_template_kwargs` from the client.
- **Declared reasoning efforts.** No upstream advertises which `reasoning_effort`
  values it accepts (vLLM serves a Qwen model that takes `xhigh`, `high`, `low`
  and `off` and refuses `medium` with a 400). An operator lists them on the
  model's page (`off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`,
  `max`), and `/v1/models` shows them as `reasoning_efforts` (null = unknown, an
  alias shows its target's) so a client such as Cerea offers only those. The
  gateway does not reject other values itself, and the model's default effort
  must be one of the declared ones (`off` and `none` are the same tier).
- **Cached tokens.** llama.cpp reports reused prompt tokens as `timings.cache_n`;
  when `usage` has no cache figure, that is recorded as the cached prompt tokens.
  A server that sends usage on every chunk (vLLM `continuous_usage_stats`) is
  counted once, from the last.

## Pystino as an upstream

Another Pystino gateway is a built-in entry on the OpenAI-compatible protocol,
like Nebius: its provider type is the protocol, and the `pystino` plugin carries
what is particular to it. There is no address to pre-fill: type the other
gateway's `/v1` address and a key you hold on it (a user of that gateway who is
allowed the models you want; no console access needed).

- **Catalogue.** Discovery reads the other gateway's `GET /v1/models`, where each
  model carries its kind, context window, output and input limits, input and
  output modalities, features, display name, description, reasoning efforts and
  default effort. They become the model's own on import, so a model that takes
  images and calls tools arrives that way, and the chat does not refuse tools
  for it. The list is public and carries **no prices** (by design: brochure
  fields only), so a model imports **without a price**: its cost comes from the
  other gateway (below). A price you type on the row anyway is kept, as the
  fallback.
- **Any OpenAI-compatible upstream.** The modalities, features, kind and limits
  of a model are read from the listing whether or not it has a price: a model
  imported with a hand-typed price used to arrive with no features at all. A
  provider whose listing says it is a Pystino (every entry carries
  `decision_forms` and a `kind`) also gets the Pystino-only fields, so a first
  provider seeded from `GATEWAY_UPSTREAM__*` is read the same way, with no
  setting of its own. Set the provider's type to Pystino in the console to get the
  update button below.
- **Updating a model.** Discovery lists only models you have not imported. If the
  other gateway changes a model (a larger window, a new feature, another
  reasoning default), open the model and press **Update from the other
  gateway**: it proposes whatever differs, you review it in the form and save.
  Features are only ever added by this, never removed, because you may have
  switched one on that a listing does not mention. A model the other gateway no
  longer lists (or no longer to your key) is reported as such.
- **Passes through unchanged.** Streaming (usage on the last chunk), tool calls,
  reasoning, images in and out, embeddings, reranking, OCR, search,
  transcription and both Decisions forms, each on the route the other gateway
  serves it on.
- **Accounting on both hops, and whose cost it is.** Each gateway records every
  call, against its own user and group, and applies its own quotas. The other
  gateway is authoritative for cost: every response to an authenticated caller
  carries what it charged for the request, computed from its own prices and
  matching its ledger row, as `usage.cost` (a number) and `usage.cost_currency`
  (an ISO code); on a stream it rides the final usage chunk (see *API
  reference*, "The charge on a response"). Yours bills each request from that
  figure: the provider's billing is *provider reported* (the default for a new
  provider of this type) and a row shows the cost source as the provider's, with
  the other gateway's figure kept beside it. Your usage figure and the other
  gateway's therefore agree in tokens and in money. The other gateway reports
  only its own charge to you: never what its providers charge it, its margins or
  other models' prices, and yours never looks past it.
  - **A typed price is the fallback, not the rule.** If you type a price on a
    model, it is used only for a request whose response reports no cost (a route
    or a reply form that carries none, a refusal, an upstream that is not a
    current Pystino). Whenever a cost is reported, it wins, whatever the price
    says. Both figures are always recorded, so the difference is visible in the
    reports. An import needs no price, and the Models screen does not flag such a
    model as needing one; without any price, cost ceilings cannot reserve ahead
    of a request.
  - **Another currency is converted** at the day's rate, like any provider-
    reported cost: the row shows your billing currency in `cost`, and the other
    gateway's own figure and currency in `upstream_cost` and
    `upstream_cost_currency` (with `cost_native`, `cost_currency` and
    `cost_fx_rate` carrying the conversion). With no rate available the request
    is billed from your price if it has one, and says so as a fallback.
  - **A provider seeded from `GATEWAY_UPSTREAM__*`** names no plugin, so it keeps
    reading no cost and billing from your prices until its type is set to
    Pystino in the console. A quota refusal on the other gateway arrives as that
    provider's error and is shown to the caller as such.
- **Privacy rules on both hops.** Yours run first: the other gateway receives the
  text as your rules left it (redacted, anonymised, or the request refused
  before anything leaves), and applies its own rules to that, on its own
  models. With *anonymise and restore*, your placeholders come back to you from
  the reply; a rule on the other gateway that blocks the text answers with its
  own refusal. A residency rule sees the provider's region as unknown (the other
  gateway's providers decide where a request runs), unless you set one in a
  catalogue override.
- **What does not pass through.** Cost on the routes and reply forms that carry
  no usage object (a streamed Responses or Messages reply, a transcription in
  text form, the vendor passthrough search route). Another gateway's aliases appear as ordinary
  models. Your `x-bill-to` and tag headers are yours: they are not forwarded.

## Melious

Melious (`https://api.melious.ai/v1`) is a vendor entry on the OpenAI-compatible
protocol, like Nebius: its provider type is the protocol, and the `melious`
plugin carries what is particular to it.

- **Catalogue.** Discovery asks `GET /v1/models?include_meta=true`, where each
  model carries its own type, modalities, context length, capabilities and EUR
  price (per million tokens, per image, per minute). Kinds, limits and prices
  therefore come from Melious itself and there is no price table to go stale.
  The reranker (`type: "reranker"`, priced per million input tokens) is kind
  **rerank**; a type added later is left out until it has been measured.
- **Reranking** is `POST /v1/rerank` on both sides, and the gateway normalises
  the replies ([Reranking](gateway.md#reranking-v1rerank)): Melious reports
  `usage: null` with the token count in `meta.billed_units`, and returns the
  documents unless told not to.
- **Decision models** (`clef`, `clef-flash`) exist upstream on `/v1/systemone`
  only. The gateway serves both its routes: `/v1/systemone` passes through, and
  `/v1/decisions` with the `input` form (predicate, choice and score questions)
  is translated to System One and the answer translated back, so a client
  written for the Cortecs shape (Cerea's reviewer) works unchanged. A predicate
  is a `noul` question; `choices` and `levels` become `criteria`. Only
  `model`, the text and the questions are sent (`preference` has no Melious
  counterpart), and a question type outside predicate, choice and score is a
  400 on `/v1/decisions` naming it.
- **Billing.** By default the gateway bills from the configured prices (a
  reranker by the tokens in `meta`). Melious also reports the cost it settled in
  `billing_cost`, beside `usage` (on a stream, on the last usage chunk):
  `energy` and `credits`, decimal strings, `credits` being the EUR equivalent
  (10,000 energy to 1 EUR at the time of reading, 2026-12-14). The gateway reads
  `credits` as the provider-reported cost in EUR on chat, embeddings and rerank,
  and records it with every request. Setting the provider's **billing mode** to
  *provider reported* bills from it (`cost_source` `provider_reported`); a
  response without it (a stream cut mid-way, decision models, the Responses and
  Messages surfaces) is billed from the configured prices and says so.
- **Router.** Melious is a router: it picks which provider serves a request, so
  the entry names no region. It says it does not log prompt or response content or
  train on traffic. `scripts/check_melious_live.py` re-checks each kind, and the
  translation, against a real key.

## Eden AI

Eden AI (`https://api.edenai.run/v3`) is a gateway to many model vendors. It is a
vendor entry on the OpenAI-compatible protocol, like Melious: its provider type is
the protocol, and the `edenai` plugin carries what is particular to it. Read from
its documentation and its public model lists on 2026-12-03, and checked on the same
day with the owner's short-lived key: streamed chat usage, the async OCR job and a
decision call were observed live (below). **Not observed**: embeddings,
transcription, rerank and images, the `/v3/upload` route, a failed OCR job; and
`scripts/` has no live check for Eden AI.

- **Shape.** Bearer auth. `POST /chat/completions`, `/embeddings` and
  `/audio/transcriptions` are OpenAI-shaped, `/images/generations` too (image
  models answer only there, never on chat), and `/rerank` is Cohere v2. Tools,
  `response_format` and `stream_options` are accepted request fields. **Streamed usage
  arrives** (observed 2026-12-03): a usage object on the last chunk before `[DONE]`
  when the gateway asks for it with `stream_options.include_usage`, as it does for any
  OpenAI-compatible provider.
- **Model ids.** A bare name (`gpt-5.6-sol`, or an alias such as
  `~claude-sonnet-latest`) lets Eden AI choose the provider; `provider/model`
  (`cohere/command-a-03-2025`) pins one.
- **Catalogue.** `GET /models` needs no key and is not OpenAI's list: each entry
  has `pricing` in **USD per token**, `capabilities`, limits and, nested, the
  `endpoints` that serve it. Discovery reads them and converts to per million;
  embedding models are listed at `/embeddings/models` and transcription models
  at `/audio/transcriptions/models` (USD per second, stored per minute). Image,
  rerank and other lists are not discovered. Decision models
  (`/alpha/decisions/models`) and OCR engines are, as [below](#eden-ai-ocr-and-decision-models).
  Models with no usable price are left out rather than imported free.
- **How models are priced.** Discovery offers **pinned `provider/model` ids**
  (`cohere/command-a-03-2025`), each priced exactly from its own endpoint's rate
  (after Eden AI's discounts). **Bare names and `~` aliases are not offered by
  default**, because Eden AI chooses the serving provider and the charge is not
  known in advance. Give the catalogue URL `?routed=true`
  (`https://api.edenai.run/v3/models?routed=true`) to list them as well; each is then
  priced at the **highest** of its endpoints' rates (input, output and cache read
  each taken separately), with the smallest context window and output limit and
  only the features and input types every endpoint has, so the ledger never records
  less than Eden AI charges. A request that lands on a cheaper endpoint is therefore
  billed above Eden AI's charge: the safe direction.
- **Billing.** From the configured prices. A non-streamed chat
  response carries a top-level `cost` (USD; observed 2026-12-03), but it is not read:
  it is Eden AI's own figure and not in the `usage` block the gateway reads. Eden AI's checkout fee is billed by Eden AI and is not modelled by
  the gateway.
- **Router.** Eden AI is a router, so the entry names no region. The
  **EU endpoint** (`https://api.eu.edenai.run/v3`, offered in the endpoint list)
  restricts it to providers Eden AI has cleared for EU residency, with no fallback
  to the global host. Which upstream served a request is not recorded.
- **Retention.** Eden AI stores no content by default; each upstream's policy applies,
  and zero data retention is an opt-in (organization setting or
  `routing.zero_data_retention`) that the gateway does not set.

### Eden AI OCR and decision models

Read from Eden AI's documentation on 2026-12-03 (`/v3/expert-models/features/ocr/ocr.md`,
`.../ocr-async.md`, `/v3/llms/file-upload.md`, `/v3/llms/decisions.md`, the
universal-ai OpenAPI reference) and its key-less `GET /v3/info/ocr/ocr_async` and
`GET /v3/alpha/decisions/models`, then **confirmed live on 2026-12-03** with the owner's
short-lived key: an async OCR job (`amazon`, a bare https PDF URL, one page, create
answered `processing` with a `public_id`, the poll `success` with
`output {number_of_pages, pages, raw_text}` and `cost` 0.0015) and a `clef-flash`
System One call (`usage {input_tokens: 210, output_tokens: 0}`). A URL Eden AI cannot
fetch is refused at create time with `{"detail": "Unable to access file URL (status
403)"}`. **Not observed**: the `/v3/upload` route used for `data:` URIs, a `fail` job,
a job that outlasts the 120 s deadline.

**OCR (`POST /v1/ocr`, ADR 0083).** Eden AI's OCR is its own shape
(`POST /v3/universal-ai`, `input.file`, an answer of `text`), not Mistral's, so the
`edenai` plugin translates both ways. Only the **async engines**
(`ocr/ocr_async/{provider}[/{model}]`, for instance `ocr/ocr_async/mistral/mistral-ocr-3`)
are offered. The synchronous `ocr/ocr/*` ones return `{text, bounding_boxes}` with no
page count and OCR is metered per page; the async output carries `number_of_pages`.
The model's upstream name is the Eden AI engine id.

- Request: an `https:` `document_url` / `image_url` is sent as `input.file`; a `data:`
  URI is first uploaded to `POST /v3/upload` and sent by file id (7-day retention on
  Eden AI's side). The job is `POST /v3/universal-ai/async`, polled at
  `GET /v3/universal-ai/async/{id}` for up to **120 seconds** (one second apart); a job
  still running then is a 504 (`upstream_timeout`) and Eden AI may still bill it.
- **`pages` is refused** (400 `pages_not_supported`): Eden AI's OCR has no page
  selection, so it would read and bill the whole document while the quota reserved the
  subset. The model's card in `GET /v1/models` says so up front, `"ocr":
  {"page_selection": false}` (true for Mistral-shaped providers, null for non-OCR
  models; see [the model list](gateway.md#surfaces)), so a client asks
  for the whole document once and caches the pages instead of taking the 400. `include_image_base64` has no effect (no images come back); other fields are
  not sent.
- Response: `pages[].markdown` is each page's lines joined by newlines (Eden AI returns
  lines and words, not markdown), with `model` and `usage_info.pages_processed`. If Eden
  AI returns no `pages` the whole `raw_text` is page 0.
- **Pages billed** are Eden AI's `number_of_pages`; if it is missing, the number of
  `pages` returned; if neither is there the request is a 502 (`eden_no_page_count`) and
  is recorded at zero, never at a count guessed from the text.
- Errors: an Eden AI HTTP error keeps its status and becomes
  `{"error": {"message", "type", "code": "eden_<status>"}}`; a failed job is a 502
  (`eden_failed`).
- Discovery lists `GET /v3/info/ocr/ocr_async` engines **priced per page** only (USD per
  1,000 pages in Eden AI's quote, stored per page). Engines priced per request, file or
  token are not offered. A provider-level id (`ocr/ocr_async/mistral`) is Eden AI's
  default model for that provider at its listed price; a pinned one
  (`.../mistral-ocr-3`) is cheaper.

**Decisions (`/v1/decisions`, `/v1/systemone`, ADR 0100).** Eden AI's "decisions" are
the same thing: typed questions about a text, answered with probabilities. Its body is
TypeSafe's System One (`state` and a `questions` object of `noul`, `choice`, `score`),
so it maps directly: `DecisionSupport(paths={"systemone": "/alpha/decisions"})`, and
the gateway translates a `decisions`-form request to it (and the answer back). The
endpoint is **alpha** and Eden AI says its shapes and prices can change without notice.
`routing` and `fallbacks` are the provider row's settings and are refused with a 400.
Eden AI refuses a `state` containing `s3://` or `gs://` (400, read as a file reference, measured
2026-12-21) unless it is an object whose only key is `text`, so the gateway always sends
`state` as `{"text": <string>}` (`DecisionSupport.state_as_text`; an object or array state is
sent as its JSON text).
Billing is the configured input price on `usage.input_tokens` (Eden AI bills input only);
its own `cost` (USD) is not read. Discovery lists `GET /v3/alpha/decisions/models` as kind
Decision with a USD-per-token price (`ovhcloud/clef-flash` at $0.04 per million input
tokens); some listed models carry `mode: evaluation` and are not documented, so check one
before relying on it. The model list on 2026-12-03: `mammoth-1`, `clef`, `clef-flash`,
`jev-latest`, `jev-preview`, `metis`.
